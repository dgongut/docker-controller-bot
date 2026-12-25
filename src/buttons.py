"""
Buttons, and the messages that carry them.

Telegram lets a message have its buttons inside, as part of it, instead of in
a keyboard under it, and titles, lists, tables and parts that unfold in its
text: a "rich message". Every screen of the bot goes out that way. The rest of
the code goes on building an InlineKeyboardMarkup and a text in Telegram's
HTML, with a few tags more, those of formatting.py; what turns the two into a
rich message, into a plain one where there are none, and reads one back, is
here and nowhere else.

A button's color says something, it is not decoration:

	green	on, chosen, answering, or what goes ahead with what was asked
	red		off, not answering, or what deletes
	blue	what the bot suggests: an update waiting. And between on and off,
			where there are three: told only of problems, or of new versions
	none	everything else, containers among them: see container_button

It knows nothing of the core, which imports it.
"""

import html
import re

from telebot.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument, InputRichMessage, InputRichMessageMedia

GREEN, RED, BLUE = "success", "danger", "primary"


# ============================================================================
# BUTTONS
# ============================================================================

def state_button(text, is_on, callback_data):
	"""A switch, or one of two: green when it is on, red when it is off."""
	return InlineKeyboardButton(text, callback_data=callback_data, style=GREEN if is_on else RED)


def choice_button(text, is_chosen, callback_data):
	"""One of many to pick from: green the ones in force. The rest are not off, just not chosen."""
	return InlineKeyboardButton(text, callback_data=callback_data, style=GREEN if is_chosen else None)


# The longest text Telegram lets a button copy.
COPIED_MAX = 256


def copy_button(text, copied):
	"""One that copies `copied`, in the app and with no word to the bot. None for what Telegram would refuse."""
	copied = str(copied or "")
	return InlineKeyboardButton(text, copy_text=CopyTextButton(text=copied)) if 1 <= len(copied) <= COPIED_MAX else None


def container_button(icon, name, callback_data):
	"""
	A container: its icon and its name, never a color. A list of names in green
	and red does not read as containers, and their icons say more than two.
	"""
	return InlineKeyboardButton(f"{icon} {name}", callback_data=callback_data)


# ============================================================================
# FROM A SCREEN TO A RICH MESSAGE
# ============================================================================

_TAG = re.compile(r"<(/?)([a-z][a-z0-9-]*)[^>]*>")


def _balanced(blocks):
	"""
	The blocks with every tag closed in the one it is opened in, and opened
	again in the next: a <b> around several paragraphs is fine in a plain
	message, and in a rich one each paragraph stands alone.
	"""
	carried = []
	for block in blocks:
		opening = "".join(tag for _name, tag in carried)
		for match in _TAG.finditer(block):
			closes, name = match.groups()
			if not closes:
				carried.append((name, match.group(0)))
			elif carried and carried[-1][0] == name:
				carried.pop()
		yield opening + block + "".join(f"</{name}>" for name, _tag in reversed(carried))


def _spaces_kept(line):
	"""Indentation, and any run of spaces, which HTML takes as a single one."""
	return re.sub(r"^ +| {2,}", lambda run: "&nbsp;" * len(run.group(0)), line)


# What a text is made of besides paragraphs. As formatting.py writes them:
# a line for each item of a list and each row of a table, so that a long one
# can be cut between two, and a <br> for a break inside.
FILE = '<tg-document src="tg://document?id=file"></tg-document>'
_BLOCK = re.compile(rf"<(pre|h[1-6]|ul|table|details|footer|blockquote)>.*?</\1>|<hr/>|{re.escape(FILE)}", re.DOTALL)
_ONLY_RICH = re.compile(r"<(?:h[1-6]|ul|table|details|footer|hr/)>")
_DETAILS = re.compile(r"<details><summary>(.*?)</summary>(.*)</details>", re.DOTALL)
# The host a message is about is written before it, and always shown in the same
# place: on a line of its own, under the title or the sentence that opens it.
_HOST_FIRST = re.compile(r"\A(🖥️ <b>[^<]*</b>) · ([^\n]+)")


# What somebody else said —why a host does not answer, in Docker's words— is a
# quote. With nothing to quote there is none, which Telegram refuses, and a long
# one shows its start and the rest when it is tapped.
QUOTE_SHOWN_WHOLE = 150


def _arranged(text):
	text = _HOST_FIRST.sub(r"\2\n\1", text or "")
	return re.sub(r"\n?<blockquote>\s*</blockquote>", "", text)


def _quote(source):
	return source.replace("<blockquote>", "<blockquote expandable>") if len(source) > QUOTE_SHOWN_WHOLE else source


def _paragraphs(text):
	"""
	Text between blocks. A line break is nothing in a rich message, so what
	goes between blank lines is a paragraph, and every other break a tag.
	"""
	blocks = [block for block in re.split(r"\n(?:[ \t]*\n)+", text.strip("\n")) if block.strip()]
	return ["<p>" + "<br>".join(_spaces_kept(line) for line in block.strip("\n").split("\n")) + "</p>"
			for block in _balanced(blocks)]


def _block(name, source):
	if name == "details":
		summary, content = _DETAILS.fullmatch(source).groups()
		return f"<details><summary>{summary}</summary>{_blocks(content)}</details>"
	if name in ("ul", "table"):
		# Every cell to the left, headers too, which go centered by themselves.
		source = re.sub(r"\n\s*", "", source).replace("<table>", "<table striped compact>")
		return re.sub(r"<(t[hd])>", r'<\1 align="left">', source)
	if name == "blockquote":
		source = _quote(source)
	return source if name in (None, "pre") else source.replace("\n", "<br>")


def _blocks(text):
	parts, at = [], 0
	for match in _BLOCK.finditer(text):
		parts += _paragraphs(text[at:match.start()])
		parts.append(_block(match.group(1), match.group(0)))
		at = match.end()
	return "".join(parts + _paragraphs(text[at:]))


def rich_html(text, markup=None):
	"""A screen in the HTML of rich messages: the text, and its buttons under it."""
	parts = [_blocks(_arranged(text))]
	for row in filter(None, markup.keyboard if goes_inside(markup) else ()):
		parts.append("<tg-button-row>")
		for button in row:
			style = f' style="{button.style}"' if button.style else ""
			does = (f'type="callback_data"{style} data="{html.escape(button.callback_data)}"' if button.callback_data
					else f'type="copy_text"{style} text="{html.escape(button.copy_text.text)}"')
			parts.append(f'<tg-button {does}>{html.escape(button.text)}</tg-button>')
		parts.append("</tg-button-row>")
	return "".join(parts)


def rich_message(text, markup=None, file=None):
	"""`file` goes where the text has FILE."""
	media = [InputRichMessageMedia(id="file", media=InputMediaDocument(file))] if file else None
	return InputRichMessage(html=rich_html(text, markup), media=media)


def needs_rich(text, markup=None):
	"""Whether a message has something only a rich one can carry."""
	return goes_inside(markup) or bool(_ONLY_RICH.search(text or ""))


def _plain_block(match):
	name, source = match.group(1), match.group(0)
	if name == "pre":
		return source
	if name == "blockquote":
		return _quote(source)
	if name == "details":
		summary, content = _DETAILS.fullmatch(source).groups()
		return f"{_plain_title(summary)}\n{plain_html(content.strip())}"
	if name == "ul":
		return "\n".join("• " + item.replace("<br>", "\n   ") for item in re.findall(r"<li>(.*?)</li>", source, re.DOTALL))
	if name == "table":
		rows = [re.findall(r"<(t[hd])>(.*?)</t[hd]>", row, re.DOTALL) for row in re.findall(r"<tr>(.*?)</tr>", source, re.DOTALL)]
		headed = any(kind == "th" for row in rows for kind, _ in row)
		return "\n".join((" · " if headed else ": ").join(cell for _, cell in row if cell)
							for row in rows if all(kind == "td" for kind, _ in row))
	inner = re.sub(r"\A<[^>]*>|</[^>]*>\Z", "", source)
	return inner if name in (None, "footer") else _plain_title(inner)


def _plain_title(text):
	return f"<b>{re.sub(r'</?b>', '', text)}</b>"


def plain_html(text):
	"""
	The same text for a message with no blocks: where Telegram refuses a rich
	one, and under a file.
	"""
	return _BLOCK.sub(_plain_block, _arranged(text)).replace("<br>", "\n")


def goes_inside(markup):
	"""Whether a message has buttons to carry inside. Without them it is a plain one."""
	return (isinstance(markup, InlineKeyboardMarkup) and any(markup.keyboard)
			and all(button.callback_data or button.copy_text for row in markup.keyboard for button in row))


# ============================================================================
# AND BACK
# ============================================================================

_RICH_TAGS = {"bold": "b", "italic": "i", "underline": "u", "strikethrough": "s", "code": "code"}


def _text_html(text):
	"""A rich text as Telegram gives it —a string, a list, or an object with more text inside— in HTML."""
	if isinstance(text, str):
		return html.escape(text, quote=False)
	if isinstance(text, list):
		return "".join(_text_html(part) for part in text)
	inner = _text_html(text.get("text") or "")
	tag = _RICH_TAGS.get(text.get("type"))
	if tag:
		return f"<{tag}>{inner}</{tag}>"
	if text.get("type") == "date_time":
		return f'<tg-time unix="{text.get("unix_time")}" format="{html.escape(text.get("date_time_format") or "")}">{inner}</tg-time>'
	# An address Telegram made a link of by itself needs no tag.
	if text.get("type") == "url" and text.get("url") and text.get("text") != text["url"]:
		return f'<a href="{html.escape(text["url"])}">{inner}</a>'
	return inner


def _received(message):
	"""The blocks of a rich message Telegram handed over, or None when it is a plain one."""
	raw = getattr(message, "json", None)
	rich = raw.get("rich_message") if isinstance(raw, dict) else None
	return (rich.get("blocks") or []) if isinstance(rich, dict) else None


def _block_text(block, inside=False):
	"""
	A block Telegram handed over, as formatting.py writes it, or None for one
	with nothing to say. `inside` a list or a table, where a break is a tag.
	"""
	kind = block.get("type")
	if kind == "divider":
		return "<hr/>"
	if kind == "list":
		items = ["<br>".join(filter(None, (_block_text(part, True) for part in item.get("blocks") or []))) for item in block.get("items") or []]
		return "\n".join(["<ul>"] + [f"<li>{item}</li>" for item in items] + ["</ul>"])
	if kind == "table":
		cell = lambda c: "th" if c.get("is_header") else "td"
		said = lambda c: _text_html(c.get("text") or "").replace("\n", "<br>")
		rows = ["".join(f"<{cell(c)}>{said(c)}</{cell(c)}>" for c in row) for row in block.get("cells") or []]
		return "\n".join(["<table>"] + [f"<tr>{row}</tr>" for row in rows] + ["</table>"])
	if kind == "details":
		return f"<details><summary>{_text_html(block.get('summary') or '')}</summary>\n{_blocks_text(block)}\n</details>"
	if kind in ("blockquote", "expandable_blockquote"):
		return f"<blockquote>{'<br>'.join(filter(None, (_block_text(part, True) for part in block.get('blocks') or [])))}</blockquote>"
	if kind == "buttons" or not block.get("text"):
		return None
	text = _text_html(block["text"])
	tag = {"pre": "pre", "footer": "footer", "heading": f"h{block.get('size')}"}.get(kind)
	if kind != "pre" and (inside or tag):
		text = text.replace("\n", "<br>")
	return f"<{tag}>{text}</{tag}>" if tag else text


def _blocks_text(message):
	return "\n\n".join(filter(None, (_block_text(block) for block in message.get("blocks") or [])))


def message_html(message):
	"""The text of one of the bot's messages, without its buttons, to send it again. None when it has none."""
	blocks = _received(message)
	if blocks is None:
		return getattr(message, "html_text", None)
	return _blocks_text({"blocks": blocks}) or None


def message_markup(message):
	"""The buttons of one of the bot's messages, inside it or under it, or None."""
	blocks = _received(message)
	if blocks is None:
		return getattr(message, "reply_markup", None)
	def back(button):
		text = html.unescape(re.sub(r"<[^>]*>", "", _text_html(button.get("text") or "")))
		if button.get("copy_text"):
			return copy_button(text, button["copy_text"].get("text"))
		return InlineKeyboardButton(text, callback_data=button["callback_data"], style=button.get("style")) if button.get("callback_data") else None
	rows = [list(filter(None, map(back, block.get("buttons") or []))) for block in blocks if block.get("type") == "buttons"]
	rows = [row for row in rows if row]
	return InlineKeyboardMarkup(keyboard=rows) if rows else None


def is_rich(message):
	"""Whether a message carries its buttons inside."""
	return _received(message) is not None
