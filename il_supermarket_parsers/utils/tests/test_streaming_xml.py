"""Streaming XML search (#174): same result as the full tree, flat memory."""

import os
import subprocess
import sys
import textwrap

import pytest

from il_supermarket_parsers.utils.xml_utils import (
    StreamedXmlList,
    get_root,
    get_root_and_search,
    get_root_tag,
    search_root,
    stream_root_and_search,
)

ROOTS = ["ChainId", "SubChainId", "StoreId", "BikoretNo"]


def _as_comparable(root, store):
    """(list of (tag, text, children...) per row, headers) for comparing results."""

    def flat(elem):
        return (elem.tag, (elem.text or "").strip(), [flat(c) for c in elem])

    rows = None if root is None else [flat(child) for child in root]
    return rows, store


def _old(path, key):
    return _as_comparable(*search_root(get_root(path), key, ROOTS))


def _new(path, key):
    return _as_comparable(*stream_root_and_search(path, key, ROOTS))


# Each case: (name, xml, list key). Covers the layouts chains really send.
CASES = [
    (
        "headers before the list",
        "<Root><ChainId>1</ChainId><StoreId>4</StoreId><Items>"
        "<Item><ItemCode>a</ItemCode><Price>1</Price></Item>"
        "<Item><ItemCode>b</ItemCode></Item></Items></Root>",
        "Items",
    ),
    (
        "header after the list",
        "<Root><ChainId>1</ChainId><Items><Item><ItemCode>a</ItemCode></Item>"
        "</Items><BikoretNo>9</BikoretNo></Root>",
        "Items",
    ),
    (
        "nested headers and namespaces",
        '<x:Root xmlns:x="urn:a"><x:Envelope><x:Header><x:ChainId>1</x:ChainId>'
        "</x:Header><x:Promotions><x:Promotion><x:PromotionId>7</x:PromotionId>"
        "<x:PromotionItems><x:Item><x:ItemCode>c</x:ItemCode></x:Item>"
        "</x:PromotionItems></x:Promotion></x:Promotions></x:Envelope></x:Root>",
        "Promotions",
    ),
    (
        "two list elements: the last one wins",
        "<Root><Items><Item><ItemCode>first</ItemCode></Item></Items>"
        "<Other><Items><Item><ItemCode>second</ItemCode></Item>"
        "<Item><ItemCode>third</ItemCode></Item></Items></Other></Root>",
        "Items",
    ),
    (
        "header inside a row is not a header",
        "<Root><StoreId>1</StoreId><Items><Item><StoreId>99</StoreId></Item>"
        "</Items></Root>",
        "Items",
    ),
    (
        "header that has children is not a header",
        "<Root><ChainId><X>1</X></ChainId><Items><Item/></Items></Root>",
        "Items",
    ),
    (
        "repeated header: last value wins",
        "<Root><StoreId>1</StoreId><Items/><StoreId>2</StoreId></Root>",
        "Items",
    ),
    (
        "case-insensitive list key",
        "<Root><ITEMS><Item><ItemCode>a</ItemCode></Item></ITEMS></Root>",
        "Items",
    ),
    (
        "document root is the list",
        "<Items><Item><ItemCode>a</ItemCode></Item><ChainId>5</ChainId></Items>",
        "Items",
    ),
    ("no list element", "<Root><ChainId>1</ChainId></Root>", "Items"),
    ("empty list", "<Root><ChainId>1</ChainId><Items></Items></Root>", "Items"),
    (
        "stores layout (sub-chains)",
        "<Root><ChainId>1</ChainId><SubChains><SubChain><SubChainId>1</SubChainId>"
        "<Stores><Store><StoreId>1</StoreId></Store><Store><StoreId>2</StoreId>"
        "</Store></Stores></SubChain></SubChains></Root>",
        "SubChains",
    ),
]


@pytest.mark.parametrize("name,xml,key", CASES, ids=[c[0] for c in CASES])
def test_streamed_result_matches_full_tree(tmp_path, name, xml, key):
    """Streaming gives the same rows and headers as search_root(get_root(...))."""
    del name
    path = tmp_path / "f.xml"
    path.write_text('<?xml version="1.0" encoding="utf-8"?>' + xml, encoding="utf-8")
    assert _new(str(path), key) == _old(str(path), key)


def test_streamed_list_len_and_reiteration(tmp_path):
    """len() is the child count and the list can be iterated more than once."""
    path = tmp_path / "f.xml"
    path.write_text(
        "<Root><Items>" + "<Item><ItemCode>a</ItemCode></Item>" * 5 + "</Items></Root>",
        encoding="utf-8",
    )
    root, _ = stream_root_and_search(str(path), "Items", ROOTS)
    assert isinstance(root, StreamedXmlList)
    assert len(root) == 5
    assert len(list(root)) == 5
    assert len(list(root)) == 5


def test_small_files_keep_the_full_tree_path(tmp_path, monkeypatch):
    """Below PARSER_STREAMING_MIN_BYTES the faster full-tree path is used."""
    path = tmp_path / "f.xml"
    path.write_text("<Root><Items><Item/></Items></Root>", encoding="utf-8")
    monkeypatch.delenv("PARSER_STREAMING_MIN_BYTES", raising=False)
    root, _ = get_root_and_search(str(path), "Items", ROOTS)
    assert not isinstance(root, StreamedXmlList)
    monkeypatch.setenv("PARSER_STREAMING_MIN_BYTES", "1")
    root, _ = get_root_and_search(str(path), "Items", ROOTS)
    assert isinstance(root, StreamedXmlList)


def test_malformed_xml_falls_back_to_recovery(tmp_path, monkeypatch):
    """A file expat rejects still parses through the old recover path."""
    monkeypatch.setenv("PARSER_STREAMING_MIN_BYTES", "1")
    path = tmp_path / "f.xml"
    path.write_bytes(
        b"<Root><ChainId>1</ChainId><Items><Item><ItemCode>a & b</ItemCode>"
        b"</Item></Items></Root>"
    )
    root, store = get_root_and_search(str(path), "Items", ROOTS)
    assert store == {"chainid": "1"}
    assert len(list(root)) == 1


@pytest.mark.parametrize("min_bytes", ["1", "999999999"])
def test_compressed_file_still_raises(tmp_path, monkeypatch, min_bytes):
    """A gzip payload fails fast on both paths instead of being parsed."""
    monkeypatch.setenv("PARSER_STREAMING_MIN_BYTES", min_bytes)
    path = tmp_path / "f.xml"
    path.write_bytes(b"\x1f\x8b\x08\x00garbage")
    with pytest.raises(Exception, match="(?i)compress|gzip"):
        get_root_and_search(str(path), "Items", ROOTS)


def test_get_root_tag_reads_only_the_root(tmp_path):
    """get_root_tag gives the document root's tag."""
    path = tmp_path / "f.xml"
    path.write_text("<Envelope><Items/></Envelope>", encoding="utf-8")
    assert get_root_tag(str(path)) == "Envelope"


_MEMORY_SCRIPT = textwrap.dedent(
    """
    import resource, sys
    from il_supermarket_parsers.utils.xml_utils import get_root_and_search
    path = sys.argv[1]
    root, store = get_root_and_search(path, "Promotions", ["ChainId", "StoreId"])
    count = sum(1 for _ in root)
    assert count == int(sys.argv[2]), (count, sys.argv[2])
    assert store == {"chainid": "7290639000004", "storeid": "004"}
    print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    """
)


def _write_promo_file(path, target_bytes):
    """Write a promo-full-shaped file of about ``target_bytes``; return row count."""
    item = "<Item><ItemCode>7290000000001</ItemCode><IsGiftItem>0</IsGiftItem></Item>"
    promo = (
        "<Promotion><PromotionId>123456</PromotionId>"
        "<PromotionDescription>sale</PromotionDescription>"
        "<PromotionStartDate>2026-12-01</PromotionStartDate>"
        f"<PromotionItems Count='50'>{item * 50}</PromotionItems></Promotion>"
    )
    rows = 0
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            '<?xml version="1.0" encoding="utf-8"?><Root><ChainId>7290639000004'
            "</ChainId><StoreId>004</StoreId><Promotions>"
        )
        while handle.tell() < target_bytes:
            handle.write(promo)
            rows += 1
        handle.write("</Promotions></Root>")
    return rows


def _peak_rss_mb(path, rows):
    """Peak RSS (MB) of a fresh process that searches and iterates ``path``."""
    env = {
        **os.environ,
        "PYTHONPATH": os.getcwd(),
        "PARSER_STREAMING_MIN_BYTES": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", _MEMORY_SCRIPT, str(path), str(rows)],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return int(result.stdout.strip().splitlines()[-1]) / 1024


def test_large_file_memory_stays_flat(tmp_path):
    """Streaming a 200 MB file costs < 100 MB more than streaming a 1 MB file.

    Measured against a small file in the same environment, so the cost of the
    imports (which differs between machines) cancels out. The full tree needs
    about 4.7x the file size (~940 MB here). This is the #174 case: a 564 MB
    Stop Market promo file that hung prod.
    """
    small = tmp_path / "small.xml"
    big = tmp_path / "big.xml"
    small_peak = _peak_rss_mb(small, _write_promo_file(small, 1_000_000))
    big_peak = _peak_rss_mb(big, _write_promo_file(big, 200_000_000))
    assert (
        big_peak - small_peak < 100
    ), f"200 MB file peak {big_peak:.0f} MB vs 1 MB file {small_peak:.0f} MB"
