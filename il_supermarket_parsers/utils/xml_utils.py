import io
import os
from collections import Counter
from typing import Optional, Union
import xml.etree.ElementTree as ET

from lxml import etree

GZIP_MAGIC_BYTES = b"\x1f\x8b"
ZIP_MAGIC_BYTES = b"PK"


def strip_namespace(tag):
    """Split the tag by the closing '}' of the namespace and return the tag part."""
    return tag.split("}", 1)[-1] if "}" in tag else tag


def is_compressed_payload(data: bytes) -> bool:
    """True when ``data`` starts with gzip or zip magic bytes."""
    if not data or len(data) < 2:
        return False
    return data[:2] in (GZIP_MAGIC_BYTES, ZIP_MAGIC_BYTES)


def raise_if_compressed(data: bytes, source: str = "") -> None:
    """Fail when a dump is still compressed.

    Extraction is the scraper's job. If the parser sees gzip/zip bytes, load
    must fail so the file is recorded as ``failed`` rather than silently
    inflated or skipped as "not picked up".
    """
    if not is_compressed_payload(data):
        return
    where = f" ({source})" if source else ""
    raise ValueError(
        f"Dump is still compressed{where}; "
        "the scraper must extract XML before parsing"
    )


def count_tag_in_xml(xml_file_path, tag_to_count):
    """recursive count the number of tags from 'tag_to_count' in 'xml_file_path'"""
    root = get_root(xml_file_path)

    # Recursive function to count "x" tags
    def count_tag_recursive(element):
        count = 0
        # If the current element tag is "x", increase the count
        if strip_namespace(element.tag).lower() == tag_to_count.lower():
            count += 1
        # Recurse through all children elements
        for child in element:
            count += count_tag_recursive(child)
        return count

    # Start counting from the root
    return count_tag_recursive(root)


def collect_unique_keys_from_xml(xml_file_path, ignore_tags=None):
    """find all the unique keys in the xml

    Args:
        xml_file_path: Path to the XML file
        ignore_tags: Optional list of tag names to ignore (will be normalized for comparison)
    """

    root = get_root(xml_file_path)

    # Set to store unique keys that have values
    keys_with_values = set()

    # Normalize ignore tags if provided
    ignore_set = None
    if ignore_tags:
        ignore_set = {normalize_tag(tag) for tag in ignore_tags}

    # Recursive function to collect keys with values
    def collect_keys_recursive(element):
        # Check if the element has a non-empty text value
        if element.text and element.text.strip():
            # Skip if this tag should be ignored
            if ignore_set is None or normalize_tag(element.tag) not in ignore_set:
                # Add the current element's tag to the set
                keys_with_values.add(element.tag)
        # Recurse through all child elements
        for child in element:
            collect_keys_recursive(child)

    # Start collecting keys from the root
    collect_keys_recursive(root)

    return keys_with_values


def normalize_tag(tag):
    """Strip namespace URI format ({URI}tag) and prefix format (prefix:tag)"""
    # First strip namespace URI format: {http://...}tag -> tag
    tag = strip_namespace(tag)
    # Then strip prefix format: xs:schema -> schema
    if ":" in tag:
        tag = tag.split(":", 1)[-1]
    return tag.lower()


def count_all_tags_in_xml(xml_file_path):
    """count all tag occurrences in the xml, returns dict {tag_name: count}"""
    root = get_root(xml_file_path)

    tag_counts = Counter()

    def count_recursive(element):
        tag_counts[strip_namespace(element.tag).lower()] += 1
        for child in element:
            count_recursive(child)

    count_recursive(root)
    return dict(tag_counts)


def collect_validation_data_from_xml(xml_file_path, id_field, ignore_tags=None):
    """Collect all validation data from XML in a single pass.

    Returns a dict with:
    - tag_count: count of id_field tags
    - xml_keys: set of unique keys with values
    - xml_counts: dict of all tag counts

    This is more memory efficient than calling the functions separately.
    """
    root = get_root(xml_file_path)

    tag_count = 0
    keys_with_values = set()
    tag_counts = Counter()

    ignore_set = None
    if ignore_tags:
        ignore_set = {normalize_tag(tag) for tag in ignore_tags}

    def collect_recursive(element):
        nonlocal tag_count

        tag = strip_namespace(element.tag)
        tag_lower = tag.lower()
        tag_counts[tag_lower] += 1

        # Count id_field tags
        if tag_lower == id_field.lower():
            tag_count += 1

        # Collect keys with values
        if element.text and element.text.strip():
            tag_normalized = normalize_tag(element.tag)
            if ignore_set is None or tag_normalized not in ignore_set:
                keys_with_values.add(element.tag)

        # Recurse through children
        for child in element:
            collect_recursive(child)

    collect_recursive(root)

    return {
        "tag_count": tag_count,
        "xml_keys": keys_with_values,
        "xml_counts": dict(tag_counts),
    }


def scan_document(document, id_field, ignore_tags=None):
    """One pass over a parsed document for the extraction verifier.

    Same results as :func:`collect_validation_data_from_xml` (``tag_count``,
    normalized ``xml_keys``, ``xml_counts``) but walks an already parsed tree
    with ``Element.iter()`` instead of re-reading the file recursively, and
    normalizes each distinct tag once.
    """
    ignore_set = {normalize_tag(tag) for tag in ignore_tags} if ignore_tags else set()
    id_lower = id_field.lower()
    lowered = {}
    normalized = {}
    tag_counts = Counter()
    keys_with_values = set()
    for element in document.iter():
        tag = element.tag
        tag_lower = lowered.get(tag)
        if tag_lower is None:
            tag_lower = lowered[tag] = strip_namespace(tag).lower()
            normalized[tag] = normalize_tag(tag)
        tag_counts[tag_lower] += 1
        text = element.text
        if text and text.strip():
            key = normalized[tag]
            if key not in ignore_set:
                keys_with_values.add(key)
    return {
        "tag_count": tag_counts.get(id_lower, 0),
        "xml_keys": keys_with_values,
        "xml_counts": dict(tag_counts),
    }


def build_value(name, constant_mapping, no_content="NO_BODY"):
    """convert entry to json"""

    content = name.text
    # missing content something like '<ManufacturerName />'
    if not content:
        content = constant_mapping.get(name.tag, no_content)
    # Nested objects are identified by child elements, not by newlines in text.
    # Victory (and others) put line breaks inside leaf fields such as ItemName.
    if len(name) > 0:
        result = {}
        for item in name.findall("*"):
            key = item.tag.lower()
            value = build_value(item, constant_mapping)
            if key in result:
                # Multiple elements with same tag - collect into a list
                if isinstance(result[key], list):
                    result[key].append(value)
                else:
                    result[key] = [result[key], value]
            else:
                result[key] = value
        return result
    return content


def xml_element_to_value(element, empty=""):
    """Independent ground-truth value for an XML element.

    Nested iff the element has child tags. Leaf text (including newlines) stays
    a string. Must not call :func:`build_value` — validation has to catch that
    function turning a leaf into ``{}``.
    """
    if len(element) == 0:
        text = element.text
        if not text:
            return empty
        return text

    result = {}
    for child in element:
        key = child.tag.lower()
        value = xml_element_to_value(child, empty=empty)
        if key not in result:
            result[key] = value
            continue
        if isinstance(result[key], list):
            result[key].append(value)
        else:
            result[key] = [result[key], value]
    return result


def change_xml_encoding(file_path):
    """change the encoding if failing with utf-8"""
    with open(file_path, "rb") as file:  # pylint: disable=unspecified-encoding
        # Read the XML file content
        content = file.read()

    content = content.decode("ISO-8859-8", errors="replace")

    # Save the file with the new encoding declaration
    with open(file_path, "wb") as file:
        file.write(
            content.replace('encoding="ISO-8859-8"', 'encoding="UTF-8"').encode("utf-8")
        )


def try_to_recover_xml(file_path):
    """try to recover the xml"""

    parser = etree.XMLParser(recover=True, encoding="utf-8")
    with open(file_path, "rb") as f:
        tree = etree.parse(f, parser)
    fixed_xml = etree.tostring(tree, pretty_print=True, encoding="utf-8").decode(
        "utf-8"
    )

    with open(file_path, "w", encoding="utf-8") as f:
        f.write(fixed_xml)


def get_root(file):
    """get ET root

    Only the first two bytes are read up front. If they are gzip (``\\x1f\\x8b``)
    or zip (``PK``) magic, parsing fails immediately without loading the body.
    Otherwise the file is parsed from disk.
    """
    with open(file, "rb") as handle:
        magic = handle.read(2)
        if is_compressed_payload(magic):
            raise_if_compressed(magic, source=file)
        handle.seek(0)
        try:
            return ET.parse(handle).getroot()
        except ET.ParseError:
            pass

    try:
        try_to_recover_xml(file)
        tree = ET.parse(file)
    except ET.ParseError:
        change_xml_encoding(file)
        tree = ET.parse(file)

    return tree.getroot()


def get_root_tag(file):
    """Tag of the document's root element, read without parsing the whole file."""
    try:
        handle, events = _iterparse_file(file)
        with handle:
            for _, elem in events:
                return elem.tag
    except ET.ParseError:
        pass
    return get_root(file).tag


def get_root_and_search(file, key_to_find, attributes_to_collect):
    """Find ``key_to_find`` in an XML file and collect header fields.

    Returns ``(list root or None, {header: text})``, the same result as
    ``search_root(get_root(file), ...)``.

    Files of ``PARSER_STREAMING_MIN_BYTES`` (default 50 MB) or more are
    streamed (see :class:`StreamedXmlList`), so memory stays flat however big
    the file is (#174). The full tree needs about 5x the file size, so a
    564 MB promo file needed ~2.6 GB. Streaming reads the file twice, so it is
    slower; smaller files (almost all of them) keep the faster full-tree
    path. Files that need recovery or re-encoding also take the full-tree
    path.
    """
    if os.path.getsize(file) >= streaming_min_bytes():
        try:
            return stream_root_and_search(file, key_to_find, attributes_to_collect)
        except ET.ParseError:
            pass
    return search_root(get_root(file), key_to_find, attributes_to_collect)


DEFAULT_STREAMING_MIN_BYTES = 50_000_000


def streaming_min_bytes():
    """File size from which XML is streamed (env PARSER_STREAMING_MIN_BYTES)."""
    raw = os.environ.get("PARSER_STREAMING_MIN_BYTES", "").strip()
    try:
        return int(raw) if raw else DEFAULT_STREAMING_MIN_BYTES
    except ValueError:
        return DEFAULT_STREAMING_MIN_BYTES


def _matches_key(tag, key_to_find):
    """True when ``tag`` (namespace ignored) is the list key."""
    return key_to_find is not None and (
        strip_namespace(tag).lower() == key_to_find.lower()
    )


def _iterparse_file(file):
    """Open ``file`` and stream ``start``/``end`` events; fail fast if compressed."""
    handle = open(file, "rb")  # pylint: disable=consider-using-with
    magic = handle.read(2)
    if is_compressed_payload(magic):
        handle.close()
        raise_if_compressed(magic, source=file)
    handle.seek(0)
    return handle, ET.iterparse(handle, events=("start", "end"))


def stream_root_and_search(file, key_to_find, attributes_to_collect):
    """Streaming version of ``search_root(get_root(file), ...)``.

    Pass 1 (this function) reads the whole file once, keeping only a few
    elements in memory, and records:
      * the header fields: leaf elements named in ``attributes_to_collect``
        that are not inside a list-key element (last value wins), and
      * how many list-key elements there are (the last one is the list, as
        in :func:`search_root`) and how many children it has.
    Pass 2 happens when the returned :class:`StreamedXmlList` is iterated.

    Raises ``ET.ParseError`` for malformed XML, before anything is returned.
    """
    wanted_headers = {s.lower() for s in attributes_to_collect or []}
    collected = {}
    match_count = 0
    last_match_children = 0

    # Each stack frame: [element, has_children, inside_a_match].
    stack = []
    handle, events = _iterparse_file(file)
    with handle:
        for event, elem in events:
            if event == "start":
                inside = bool(stack) and stack[-1][2]
                if stack:
                    stack[-1][1] = True
                    if stack[-1][2] == "match":
                        last_match_children += 1
                if not inside and _matches_key(elem.tag, key_to_find):
                    match_count += 1
                    last_match_children = 0
                    stack.append([elem, False, "match"])
                else:
                    stack.append([elem, False, "inside" if inside else False])
                continue

            # "end": collect a header leaf, then free the element.
            _, has_children, inside = stack.pop()
            if (
                stack
                and not inside
                and not has_children
                and strip_namespace(elem.tag).lower() in wanted_headers
            ):
                collected[strip_namespace(elem.tag).lower()] = elem.text
            if stack:
                del stack[-1][0][-1]  # the ended element is its parent's last child

    if match_count == 0:
        return None, collected
    return (
        StreamedXmlList(file, key_to_find, match_count, last_match_children),
        collected,
    )


class StreamedXmlList:
    """The list-key element of a file, read lazily one child at a time.

    Behaves like the element for what the converters use: ``iter()`` gives
    its direct children in order (each one complete), ``len()`` gives their
    count, and ``tag`` its tag. Every iteration re-reads the file and frees
    each child once the caller moves on, so memory stays flat (#174).
    """

    def __init__(self, file, key_to_find, match_number, child_count):
        self.file = file
        self.key_to_find = key_to_find
        self.match_number = match_number  # 1-based: which list-key element
        self.child_count = child_count
        self.tag = key_to_find

    def __len__(self):
        return self.child_count

    def __iter__(self):
        # Each stack frame: [element, role]. Roles: "match" = the list element,
        # "row" = its direct children, "inside" = below a row, "skip" = another
        # list-key element (and below it), "other" = anything else.
        stack = []
        matches_seen = 0
        handle, events = _iterparse_file(self.file)
        with handle:
            for event, elem in events:
                if event == "start":
                    parent_role = stack[-1][1] if stack else "other"
                    if parent_role == "match":
                        role = "row"
                    elif parent_role in ("row", "inside"):
                        role = "inside"
                    elif parent_role == "skip":
                        role = "skip"
                    elif _matches_key(elem.tag, self.key_to_find):
                        matches_seen += 1
                        role = "match" if matches_seen == self.match_number else "skip"
                    else:
                        role = "other"
                    stack.append([elem, role])
                    continue

                _, role = stack.pop()
                if role == "row":
                    yield elem
                if role == "match":
                    return  # nothing after the list is needed
                if role != "inside" and stack:
                    del stack[-1][0][-1]  # free it: it is the parent's last child


def search_root(document, key_to_find, attributes_to_collect):
    """Find ``key_to_find`` in a parsed document and collect header fields.

    Returns ``(list root or None, {header: text})``, like
    :func:`get_root_and_search`, without parsing the file again.
    """
    root_store = {}
    root = _get_root(document, key_to_find, attributes_to_collect, root_store)
    return root, root_store


def _get_root(root, key_to_find, attributes_to_collect, collected):
    if strip_namespace(root.tag).lower() == key_to_find.lower():
        return root

    found_root = None
    for sub in list(root):
        # collect attributes
        if (
            len(list(sub)) == 0
            and attributes_to_collect is not None
            and any(
                strip_namespace(sub.tag).lower() == s.lower()
                for s in attributes_to_collect
            )
        ):
            collected[strip_namespace(sub.tag).lower()] = sub.text
        else:
            possible_root = _get_root(
                sub, key_to_find, attributes_to_collect, collected
            )

            # we are collecting also the infomration after the root
            if possible_root is not None:
                found_root = possible_root
    return found_root


def decode_bytes_to_string(content: bytes) -> str:
    """Decode bytes to string using a prioritized encoding fallback chain.

    Tries encodings in order: UTF-8 -> UTF-16 -> ISO-8859-8 (with replacement).
    This handles BOM-prefixed UTF-16 files (e.g., starting with b'\\xff\\xfe')
    which would otherwise be corrupted by direct ISO-8859-8 fallback.
    """
    # Try UTF-8 first (most common)
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # Try UTF-16 (handles BOM automatically: \xff\xfe for LE, \xfe\xff for BE)
    try:
        return content.decode("utf-16")
    except UnicodeDecodeError:
        pass

    # Final fallback to ISO-8859-8 (Hebrew encoding) with replacement
    return content.decode("ISO-8859-8", errors="replace")


def get_root_from_content(
    file_content: Union[str, bytes], file_path: Optional[str] = None
):
    """get ET root from file content (bytes or string) or file path"""
    if isinstance(file_content, bytes):
        raise_if_compressed(file_content[:2], source=file_path or "")
        content_str = decode_bytes_to_string(file_content)
    else:
        content_str = file_content

    try:
        root = ET.fromstring(content_str)
    except ET.ParseError:
        # Try to recover XML
        try:
            parser = etree.XMLParser(recover=True, encoding="utf-8")
            root = etree.fromstring(content_str.encode("utf-8"), parser)
            root = ET.fromstring(etree.tostring(root, encoding="unicode"))
        except ET.ParseError:
            # Try with different encoding (fallback already attempted in decode_bytes_to_string,
            # but re-decoding may help if initial decode chose wrong encoding)
            try:
                if isinstance(file_content, bytes):
                    content_str = decode_bytes_to_string(file_content)
                root = ET.fromstring(content_str)
            except ET.ParseError:
                if file_path:
                    # Fallback to file-based parsing
                    return get_root(file_path)
                raise

    return root


def get_root_and_search_from_content(
    file_content: Union[str, bytes],
    key_to_find: str,
    attributes_to_collect: Optional[list] = None,
    file_path: Optional[str] = None,
):
    """get the root and search for the key from file content or path"""
    return search_root(
        get_root_from_content(file_content, file_path),
        key_to_find,
        attributes_to_collect,
    )


def iterparse_streaming(
    file_content: Union[str, bytes, io.BytesIO], file_path: Optional[str] = None
):
    """
    Create streaming XML parser that can handle both file paths and in-memory content

    Args:
        file_content: XML content as bytes, string, or BytesIO, or None if using file_path
        file_path: Optional file path (used if file_content is None)

    Yields:
        (event, element) tuples from iterparse
    """
    if file_path:
        # Use file-based iterparse
        context = ET.iterparse(file_path, events=("start", "end"))
    elif isinstance(file_content, io.BytesIO):
        # Already a file-like object
        context = ET.iterparse(file_content, events=("start", "end"))
    else:
        # Convert content to BytesIO
        if isinstance(file_content, str):
            file_content = file_content.encode("utf-8")
        elif not isinstance(file_content, bytes):
            raise ValueError(f"Unsupported file_content type: {type(file_content)}")

        file_like = io.BytesIO(file_content)
        context = ET.iterparse(file_like, events=("start", "end"))

    return context
