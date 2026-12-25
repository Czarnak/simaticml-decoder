"""Reconstruct an SCL network from its tokenised AST.

SCL networks do not *fold* — they are already textual, just stored as an ordered,
interleaved stream of Access / Token / comment elements (SIMATICML_READING_GUIDE.md
"SCL Is a Tokenized AST"). Reconstruction is ordered concatenation, reusing
operand.render for the Access elements. This is a distinct operation from graph
folding, hence a separate module.
"""

from __future__ import annotations

from xml.etree import ElementTree as ET

from . import model, operand, parse


_MAX_REPEAT = 1_000

_CALL_METADATA = frozenset(
    {"TemplateValue", "IntegerAttribute", "DateAttribute", "BooleanAttribute", "StringAttribute"}
)


def reconstruct(st: model.StructuredText) -> str:
    """model.StructuredText -> SCL source text.

    parse._parse_structured_text stores Access uses as model.Access (so operand
    rendering and the xref work) and every other token as its raw element. We
    walk that stream in order and concatenate: Tokens contribute their literal
    text, Access nodes their rendered operand, comments their (wrapped) content.
    """
    text = "".join(_render_item(item) for item in st.items)
    return "\n".join(line.rstrip() for line in text.splitlines()).strip()


def _render_item(item: object) -> str:
    if isinstance(item, model.Access):
        if item.operand is not None:
            return operand.render(item)
        # A call or expression: parse keeps its element children in ``raw``.
        children = item.raw.get("children", {}).values()
        return "".join(_render_element(child) for child in children) or operand.render(item)
    if isinstance(item, ET.Element):
        return _render_element(item)
    return str(item)


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _render_element(elem: ET.Element) -> str:
    local = _local(elem.tag)

    if local == "Token":
        return elem.get("Text", "")

    if local in ("LineComment", "Comment", "Comment_G"):
        return _render_comment(elem)

    if local == "Text":
        return elem.text or ""

    if local == "Blank":
        return " " * _count(elem)

    if local == "NewLine":
        return "\n" * _count(elem)

    if local == "Access":
        return _render_item(parse._parse_access(elem))

    if local in ("Instruction", "CallInfo"):
        return _render_call(elem, quote=local == "CallInfo")

    if local == "Parameter":
        # Named call parameter; its ":=" or "=>" is one of the child tokens.
        return elem.get("Name", "") + _render_children(elem)

    # Unknown token type: keep whatever text it carries so nothing is lost.
    text = "".join(elem.itertext())
    return text


def _render_children(elem: ET.Element) -> str:
    return "".join(_render_element(child) for child in elem)


def _count(elem: ET.Element) -> int:
    """``Num`` of a Blank/NewLine: absent means one. Bounded, since input is untrusted."""
    number = elem.get("Num", "1")
    return min(int(number), _MAX_REPEAT) if number.isdecimal() else 1


def _render_call(elem: ET.Element, *, quote: bool) -> str:
    """The callee followed by its argument tokens.

    An instance call has no name here: the instance is the Access in front of it, or
    an ``Instance`` child. Type and block metadata children are not source text.
    """
    name = elem.get("Name", "")
    callee = f'"{name}"' if quote and name else name
    arguments: list[str] = []
    for child in elem:
        local = _local(child.tag)
        if local == "Instance":
            instance = parse._parse_instance(child)
            symbol = model.Symbol(components=instance.components)
            callee = operand.render(model.Access(uid="", scope=instance.scope, operand=symbol))
        elif local not in _CALL_METADATA:
            arguments.append(_render_element(child))
    return callee + "".join(arguments)


def _render_comment(elem: ET.Element) -> str:
    """Render an SCL comment. Multi-line content becomes a (* ... *) block."""
    text = "".join(elem.itertext())
    if not text.strip():
        return ""
    if "\n" in text.strip():
        return f"(*{text}*)" if text.startswith("\n") else f"(*\n{text}\n*)"
    return f"// {text.strip()}"
