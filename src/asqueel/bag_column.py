"""GenRoBag XML stored in X columns."""
from datetime import datetime, time
from xml.etree import ElementTree
from xml.parsers.expat import errors
from xml.sax import SAXParseException

from genro_bag import Bag, BagResolver
from genro_tytx import to_tytx
from genro_tytx.registry import get_type_entry


def _text_and_type(value):
    if isinstance(value, datetime):
        return value.isoformat(), 'DHZ' if value.utcoffset() is not None else 'DH'
    if isinstance(value, time):
        return value.isoformat(), 'H'
    if isinstance(value, (dict, list)):
        return to_tytx(value).removesuffix('::JS'), 'JS'
    entry = get_type_entry(value)
    if entry is None:
        return str(value), 'T'
    code, serialize, _ = entry
    return serialize(value), code


def bag_column_xml(bag):
    """Let Bag write the XML structure and escaping, with GenRoBag type markers."""
    document = bag.deepcopy()
    for node in document.traverse():
        for key, value in node.attr.items():
            if isinstance(value, BagResolver) or key == 'xmlns' or key.startswith(('xml:', 'xmlns:')):
                continue
            text, code = _text_and_type(value)
            node.attr[key] = f'{text}::{code}'
        value = node.static_value
        if isinstance(value, Bag):
            if not value:
                node.attr['_T'] = 'BAG'
        elif not isinstance(value, str) and node.resolver is None:
            node.static_value, node.attr['_T'] = _text_and_type(value)
    return f'<GenRoBag>{document.to_xml()}</GenRoBag>'


def read_bag_column(xml):
    if xml is None:
        return Bag()
    try:
        return Bag.from_xml(xml)
    except SAXParseException as exc:
        # Older writers emitted sibling elements without a document root.
        if exc.getMessage() != errors.XML_ERROR_JUNK_AFTER_DOC_ELEMENT:
            raise
        if isinstance(xml, bytes):
            xml = xml.decode()
        wrapped = f'<fragment>{xml}</fragment>'
        try:
            root = ElementTree.fromstring(wrapped)
        except ElementTree.ParseError:
            raise exc from None
        if any((child.tail or '').strip() for child in root):
            raise
        return Bag.from_xml(wrapped)['fragment']
