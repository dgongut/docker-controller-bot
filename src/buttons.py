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

A text can have buttons of its own too, written in it as one more tag: a name
that opens what it names, link(), and a row of them between two of its parts,
row(). They go where they are written, and come back with the text.

It knows nothing of the core, which imports it.
"""

import html
import re

from telebot.types import CopyTextButton, DisabledButton, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument, InputRichMessage, InputRichMessageMedia

GREEN, RED, BLUE = "success", "danger", "primary"
# Of a button that reads as a link, with no border: only for link().
LINK = "link"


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


def disabled_button(text):
	"""One that only says something: it cannot be pressed."""
	return InlineKeyboardButton(text, disabled=DisabledButton())


def page_row(page, pages, callback_data):
	"""The row that goes from a page to the others: `callback_data(n)` is what opens page n."""
	arrow = lambda icon, to: InlineKeyboardButton(icon, callback_data=callback_data(to))
	return (([arrow("◀️", page - 1)] if page > 0 else []) + [disabled_button(f"{page + 1}/{pages}")]
			+ ([arrow("▶️", page + 1)] if page < pages - 1 else []))


# ============================================================================
# BUTTONS IN A TEXT
# ============================================================================

def _tag(button):
	"""A button, in the HTML of rich messages."""
	style = f' style="{button.style}"' if button.style else ""
	if button.callback_data:
		does = f'type="callback_data"{style} data="{html.escape(button.callback_data)}"'
	elif button.copy_text:
		does = f'type="copy_text"{style} text="{html.escape(button.copy_text.text)}"'
	else:
		does = f'type="disabled"{style}'
	return f"<tg-button {does}>{html.escape(button.text)}</tg-button>"


def link(text, callback_data):
	"""A name in a text, in a list or in a table, that opens something. `text` as it is, not in HTML yet."""
	return _tag(InlineKeyboardButton(str(text), callback_data=callback_data, style=LINK))


def link_text(text, callback_data):
	"""
	What the only container named in a text is called there, when tapping it
	sends `callback_data`; None when not, or when it names several: that is a
	list, which can say a service and not its container.
	"""
	named = [(attributes, says) for attributes, says in _BUTTON.findall(text or "") if f'style="{LINK}" data="open|' in attributes]
	return next((html.unescape(says) for attributes, says in named if len(named) == 1 and f'data="{html.escape(callback_data)}"' in attributes), None)


def row(buttons, about=None):
	"""
	A row of buttons between two parts of a text. `about` is what they are
	about when only what is above them says so, for where they cannot be there:
	under a plain message, they are all together.
	"""
	about = f' about="{html.escape(str(about))}"' if about is not None else ""
	return f"<tg-button-row{about}>{''.join(map(_tag, buttons))}</tg-button-row>"


def rows(buttons, columns, about=None):
	"""Several, with as many buttons in each as `columns` says, a line each."""
	return "\n".join(row(buttons[start:start + columns], about) for start in range(0, len(buttons), columns))


_ROW = re.compile(r'<tg-button-row(?: about="([^"]*)")?>(.*?)</tg-button-row>', re.DOTALL)
_BUTTON = re.compile(r"<tg-button ([^>]*)>(.*?)</tg-button>", re.DOTALL)


# A part that unfolds, up to the first that ends: none has another inside.
_FOLDED = re.compile(r"<details(?: open)?>(<summary>.*?</summary>.*?</details>)", re.DOTALL)


def without_buttons(text):
	"""
	A text with none of its buttons: a row of them goes, and with it the part
	that unfolded to nothing else, and a name that opened something is only a name.
	"""
	text = _BUTTON.sub(r"\2", re.sub(rf"\n?{_ROW.pattern}", "", text or "", flags=re.DOTALL))
	return re.sub(r"\n?<details(?: open)?><summary>(?:(?!</summary>).)*</summary>\s*</details>", "", text, flags=re.DOTALL)


def opened_at(text, callback_data):
	"""A text with the part that has this button unfolded, as whoever pressed it had it."""
	if not text or not callback_data:
		return text
	pressed = f'data="{html.escape(callback_data)}"'
	return _FOLDED.sub(lambda part: f"<details open>{part.group(1)}" if pressed in part.group(1) else part.group(0), text)


def length(text):
	"""
	How long a text is for whoever reads it: what its buttons say counts, and
	what they send does not. A `&` is one character, however it is written.
	"""
	return len(html.unescape(re.sub(r"</?tg-button[^>]*>", "", text)))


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
_BLOCK = re.compile(rf"<(pre|h[1-6]|ul|table|details|footer|blockquote)(?: open)?>.*?</\1>|<tg-button-row[^>]*>.*?</tg-button-row>|<hr/>|{re.escape(FILE)}", re.DOTALL)
_ONLY_RICH = re.compile(r"<(?:(?:h[1-6]|ul|table|details(?: open)?|footer|hr/)>|tg-button)")
_DETAILS = re.compile(r"<details( open)?><summary>(.*?)</summary>(.*)</details>", re.DOTALL)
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
		opened, summary, content = _DETAILS.fullmatch(source).groups()
		return f"<details{opened or ''}><summary>{summary}</summary>{_blocks(content)}</details>"
	if name in ("ul", "table"):
		# Every cell to the left, headers too, which go centered by themselves.
		source = re.sub(r"\n\s*", "", source).replace("<table>", "<table striped compact>")
		return re.sub(r"<(t[hd])>", r'<\1 align="left">', source)
	if name == "blockquote":
		source = _quote(source)
	if source.startswith("<tg-button-row"):
		return re.sub(r"\A<[^>]*>", "<tg-button-row>", source)
	return source if name in (None, "pre") else source.replace("\n", "<br>")


def _blocks(text):
	parts, at = [], 0
	for match in _BLOCK.finditer(text):
		parts += _paragraphs(text[at:match.start()])
		parts.append(_block(match.group(1), match.group(0)))
		at = match.end()
	return "".join(parts + _paragraphs(text[at:]))


def rich_html(text, markup=None):
	"""A screen in the HTML of rich messages: the text, with the buttons it has, and the others under it."""
	under = filter(None, markup.keyboard if goes_inside(markup) else ())
	return _blocks(_arranged(text)) + "".join(map(row, under))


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
		_opened, summary, content = _DETAILS.fullmatch(source).groups()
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
	one, and under a file. Without its buttons: see plain_markup.
	"""
	return _BLOCK.sub(_plain_block, _arranged(without_buttons(text))).replace("<br>", "\n")


# The most buttons Telegram takes under a message. Inside one it takes more:
# four hundred, the most it has been tried with.
KEYBOARD_MAX = 100


def _button(text, does):
	"""A button from what it does: `callback_data`, `copy_text`, `disabled`, and its `style`. None for any other."""
	if does.get("callback_data"):
		return InlineKeyboardButton(text, callback_data=does["callback_data"], style=does.get("style"))
	if does.get("copy_text"):
		return copy_button(text, does["copy_text"])
	return disabled_button(text) if "disabled" in does else None


def _written(source):
	"""The buttons of a row as row() writes them."""
	for attributes, text in _BUTTON.findall(source):
		has = {name: html.unescape(value) for name, value in re.findall(r'([a-z]+)="([^"]*)"', attributes)}
		yield _button(html.unescape(text), {has["type"]: has.get("data") or has.get("text"), "style": has.get("style")})


def plain_markup(text, markup=None):
	"""
	The buttons of a plain message: the rows its text would have had inside,
	and then its own. The names that open something are left as names.
	"""
	inside = []
	for about, source in _ROW.findall(text or ""):
		if about:
			# On a line of its own: with what it is about, two do not fit in one.
			for button in _written(source):
				button.text = f"{html.unescape(about)} · {button.text}"
				inside.append([button])
		else:
			inside.append(list(_written(source)))
	if not inside:
		return markup
	under = [row for row in getattr(markup, "keyboard", None) or [] if row]
	room = KEYBOARD_MAX - sum(map(len, under))
	kept = []
	for buttons in inside:
		room -= len(buttons)
		if room < 0:
			break
		kept.append(buttons)
	return InlineKeyboardMarkup(keyboard=kept + under)


def goes_inside(markup):
	"""Whether a message has buttons to carry under its text, and inside. Without them it is a plain one."""
	return (isinstance(markup, InlineKeyboardMarkup) and any(markup.keyboard)
			and all(button.callback_data or button.copy_text or button.disabled for row in markup.keyboard for button in row))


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
	if text.get("type") == "button":
		button = _received_button(text.get("button") or {})
		return _tag(button) if button else ""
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


def _received_button(button):
	"""A button Telegram handed over, or None for one the bot does not send."""
	text = html.unescape(re.sub(r"<[^>]*>", "", _text_html(button.get("text") or "")))
	return _button(text, dict(button, copy_text=(button.get("copy_text") or {}).get("text")))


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
		return f"<details{' open' if block.get('is_open') else ''}><summary>{_text_html(block.get('summary') or '')}</summary>\n{_blocks_text(block)}\n</details>"
	if kind in ("blockquote", "expandable_blockquote"):
		return f"<blockquote>{'<br>'.join(filter(None, (_block_text(part, True) for part in block.get('blocks') or [])))}</blockquote>"
	if kind == "buttons":
		return row(_received_row(block)) if _received_row(block) else None
	if not block.get("text"):
		return None
	text = _text_html(block["text"])
	if kind == "pre" and block.get("language"):
		text = f'<code class="language-{html.escape(block["language"])}">{text}</code>'
	tag = {"pre": "pre", "footer": "footer", "heading": f"h{block.get('size')}"}.get(kind)
	if kind != "pre" and (inside or tag):
		text = text.replace("\n", "<br>")
	return f"<{tag}>{text}</{tag}>" if tag else text


def _blocks_text(message):
	return "\n\n".join(filter(None, (_block_text(block) for block in message.get("blocks") or [])))


def _received_row(block):
	return list(filter(None, map(_received_button, block.get("buttons") or [])))


def _under(blocks):
	"""Where the buttons under the text begin: the rows with nothing after them. Any other is part of it."""
	at = len(blocks)
	while at and blocks[at - 1].get("type") == "buttons":
		at -= 1
	return at


def message_html(message):
	"""
	The text of one of the bot's messages, to send it again: with the buttons
	it has inside, and without the ones under it. None when it has none.
	"""
	blocks = _received(message)
	if blocks is None:
		return getattr(message, "html_text", None)
	return _blocks_text({"blocks": blocks[:_under(blocks)]}) or None


def message_markup(message):
	"""The buttons under the text of one of the bot's messages, inside it or not, or None."""
	blocks = _received(message)
	if blocks is None:
		return getattr(message, "reply_markup", None)
	found = [buttons for buttons in map(_received_row, blocks[_under(blocks):]) if buttons]
	return InlineKeyboardMarkup(keyboard=found) if found else None


def message_callbacks(message):
	"""What each button of one of the bot's messages sends, the ones in its text too. None when that is not known."""
	blocks = _received(message)
	if blocks is None:
		keyboard = getattr(getattr(message, "reply_markup", None), "keyboard", None)
		return [button.callback_data for buttons in keyboard for button in buttons if button.callback_data] if isinstance(keyboard, list) else None
	def sent(part):
		if isinstance(part, list):
			return [data for one in part for data in sent(one)]
		if not isinstance(part, dict):
			return []
		return ([part["callback_data"]] if part.get("callback_data") else []) + sent(list(part.values()))
	return sent(blocks)


def is_rich(message):
	"""Whether a message carries its buttons inside."""
	return _received(message) is not None
