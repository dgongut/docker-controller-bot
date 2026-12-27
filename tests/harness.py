"""
Loads the bot for testing, without Telegram and without Docker.

The bot is a single module that does its whole setup at import time: it
validates the environment, resolves storage, runs migrations and instantiates
the Telegram client. Importing it under a temporary storage root and a stubbed
Docker client is enough to exercise almost everything without a daemon or a
token, which is what makes these tests runnable anywhere.
"""

import html.parser
import importlib.util
import os
import sys
import tempfile
import warnings
from unittest.mock import MagicMock

warnings.filterwarnings("ignore")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The bot's code, which runs from here: in the image it is all of /app.
SRC = os.path.join(REPO, "src")
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

# Variables the bot refuses to start without. The values only have to be
# well-formed: nothing here ever reaches Telegram.
#
# CONTAINER_NAME is in here on purpose even though the bot no longer needs it:
# the tests run outside a container, where there is no /proc/self/mountinfo to
# read, so this is what keeps the fallback path — matching the name on the
# local host — under test. The detection path itself is covered by
# test_identity.py against captured /proc files, and by the tests that stand in
# for own_container_ids().
BOOTSTRAP_ENV = {
	"TELEGRAM_TOKEN": "111111:test-token",
	"TELEGRAM_ADMIN": "4405089",
	"CONTAINER_NAME": "docker-controller-bot",
}

# Set as soon as this module is imported, before anything can pull in config,
# which reads the environment once at import time and exits when the token is
# missing.
os.environ.update(BOOTSTRAP_ENV)

# The ones that moved into /settings. Cleared by default so a test starts from
# the documented defaults instead of whatever is in the developer's shell.
SETTINGS_ENV = (
	"LANGUAGE", "BUTTON_COLUMNS", "EXTENDED_MESSAGES", "MULTI_SELECTION",
	"CHECK_UPDATES", "CHECK_UPDATE_EVERY_HOURS",
	"CHECK_UPDATE_STOPPED_CONTAINERS", "TELEGRAM_NOTIFICATION_CHANNEL",
)


def tempdir():
	"""A throwaway directory, for the tests that need a file to read."""
	import tempfile
	return tempfile.mkdtemp()


def temp_storage(env=None, legacy=False, seed_files=None):
	"""
	Points the store at a fresh temporary root and returns it.

	`legacy` maps the 4.x directory instead of the 5.0 one, so the upgrade path
	can be exercised. `seed_files` writes files into it first, which is how a
	pre-existing 4.x install is simulated.
	"""
	if SRC not in sys.path:
		sys.path.insert(0, SRC)
	import store

	root = tempfile.mkdtemp()
	# The 4.x update cache lived at ./cache/, relative to the working
	# directory, so tests have to run from somewhere disposable.
	os.chdir(root)

	store.CONFIG_ROOT = os.path.join(root, "config")
	store.LEGACY_ROOT = os.path.join(root, "schedule")
	os.makedirs(store.LEGACY_ROOT if legacy else store.CONFIG_ROOT)
	store._root = None
	store.reload()

	for name in SETTINGS_ENV:
		os.environ.pop(name, None)
	os.environ.update(BOOTSTRAP_ENV)
	os.environ.update(env or {})

	for relative, content in (seed_files or {}).items():
		path = os.path.join(store.LEGACY_ROOT if legacy else store.CONFIG_ROOT, relative)
		os.makedirs(os.path.dirname(path), exist_ok=True)
		with open(path, "w", encoding="utf-8") as handle:
			handle.write(content)

	return store, root


# Modules that register commands or inline-button callbacks by being imported.
# The entry point imports them in this order for the same reason.
REGISTRARS = ("commands", "callbacks", "schedules")


_loaded = None


def load_bot(env=None, real_docker=False):
	"""
	Imports the core module under a temporary storage root, followed by
	whatever registers commands and callbacks.

	Cached, and deliberately so: there is one bot per process. Importing it
	twice would hit the callback registry's duplicate check, which is there to
	stop two handlers claiming one button. `env` therefore only applies to the
	first call, which is why anything asserting on start-up values snapshots
	them instead of reading them live.

	Docker is stubbed rather than mocked selectively: the core builds a
	DockerManager at import time, and the unit tests need no daemon.
	`real_docker` leaves it alone, for test_real_docker.py, which runs in a
	process of its own for exactly that reason.
	"""
	global _loaded
	if _loaded is not None:
		return _loaded

	store, root = temp_storage(env)

	if not real_docker:
		import docker
		# Both entry points the bot uses: from_env for anything still resolving
		# the environment, DockerClient for the host registry.
		docker.from_env = lambda *args, **kwargs: MagicMock()
		docker.DockerClient = lambda *args, **kwargs: MagicMock()

	import host_registry
	host_registry.reset()

	# Nothing here reaches Telegram. What a test does not stand in for gets the
	# answer its made-up token would, without asking for it.
	from telebot import apihelper

	def unreachable(token, method_name, **kwargs):
		raise apihelper.ApiTelegramException(method_name, None, {"error_code": 404, "description": "Not Found"})
	apihelper._make_request = unreachable

	core = _import("core")
	# No /logs is followed unless a test asks: its thread repaints the message
	# for half a minute, well past the test that sent it.
	core.LOGS_FOLLOW_FOR = 0
	if not real_docker:
		# With a stand-in for Docker there is nothing unused, and nothing
		# would be asked: as when it cannot be told, unless a test says.
		core.DockerManager.prune_preview = lambda self, collection: None
	for name in REGISTRARS:
		# Once each, like the entry point: commands imports schedules itself,
		# and running a registrar twice registers its callbacks twice.
		if name not in sys.modules or sys.modules[name].__dict__.get("core") is not core:
			_import(name)
	_loaded = (core, store, root)
	return _loaded


def _import(name):
	spec = importlib.util.spec_from_file_location(name, os.path.join(SRC, f"{name}.py"))
	module = importlib.util.module_from_spec(spec)
	sys.modules[name] = module
	spec.loader.exec_module(module)
	return module


def quiet(module):
	"""Silences the message queue, for tests that trigger error paths."""
	module.send_message = lambda *args, **kwargs: None
	module.edit_message_text = lambda *args, **kwargs: None
	module.delete_message = lambda *args, **kwargs: None


def keyboard_callbacks(markup):
	"""Every callback_data in a keyboard, row by row. The ones that only copy have none."""
	return [button.callback_data for row in markup.keyboard for button in row if button.callback_data]


def keyboard_labels(markup):
	"""Every button label in a keyboard."""
	return [button.text for row in markup.keyboard for button in row]


def keyboard_styles(markup):
	"""The color of every button in a keyboard, by its label: "success", "danger", "primary" or None."""
	return {button.text: button.style for row in markup.keyboard for button in row}


def capture_edit(module, function, *args):
	"""
	Runs a function that repaints a message and returns the markup it sent.

	The rendering helpers edit in place instead of returning anything, so the
	only way to look at what they built is to intercept the edit.
	"""
	captured = {}
	original = module.edit_message_text
	module.edit_message_text = lambda text, chat, message, **kwargs: captured.update(
		text=text, markup=kwargs.get("reply_markup"))
	try:
		function(*args)
	finally:
		module.edit_message_text = original
	return captured["text"], captured["markup"]


class Rich(html.parser.HTMLParser):
	"""
	The HTML of a rich message as the blocks Telegram makes of it. Raises on
	what it would refuse, or lose.
	"""

	INLINE = {"b": "bold", "i": "italic", "u": "underline", "s": "strikethrough", "code": "code", "a": "url", "tg-time": "date_time"}
	TEXTS = {"p": "paragraph", "pre": "pre", "footer": "footer", **{f"h{size}": "heading" for size in range(1, 7)}}

	def __init__(self, content):
		super().__init__(convert_charrefs=True)
		# Where the next block goes, and the text being written, innermost last.
		self.blocks, self.count, self.stack, self.button = [], 0, [], None
		self.into, self.writing = [self.blocks], []
		assert len(content) <= 32768, "too long"
		self.feed(content)
		self.close()
		assert not self.stack, content[-200:]
		assert self.count <= 500, "too many blocks"

	def _add(self, block):
		assert not self.writing, f"a {block['type']} inside a text"
		self.count += 1
		self.into[-1].append(block)
		return block

	def _write(self, text):
		self.writing.append(text)
		self.in_line = False
		return text

	def handle_starttag(self, tag, attrs):
		attrs = dict(attrs)
		self.stack.append(tag)
		if tag in self.TEXTS:
			block = self._add({"type": self.TEXTS[tag], "text": []})
			if block["type"] == "heading":
				block["size"] = int(tag[1])
			if block["type"] == "pre":
				self.last_pre = block
			self._write(block["text"])
		elif tag == "tg-button-row":
			self.row = self._add({"type": "buttons", "buttons": []})["buttons"]
		elif tag == "tg-button":
			assert (self.stack[-2] == "tg-button-row" or self.writing) and attrs["type"] in ("callback_data", "copy_text", "disabled")
			assert attrs.get("style") in (None, "success", "danger", "primary", "link"), attrs
			assert attrs.get("style") != "link" or attrs["type"] == "callback_data", attrs
			if attrs["type"] == "disabled":
				self.button = {"text": "", "disabled": {}}
			elif attrs["type"] == "copy_text":
				assert 1 <= len(attrs["text"]) <= 256, attrs
				self.button = {"text": "", "copy_text": {"text": attrs["text"]}}
			else:
				assert 1 <= len(attrs["data"].encode()) <= 64, attrs
				self.button = {"text": "", "callback_data": attrs["data"]}
			if attrs.get("style"):
				self.button["style"] = attrs["style"]
		elif tag == "blockquote":
			paragraph = {"type": "paragraph", "text": []}
			self._add({"type": "expandable_blockquote" if "expandable" in attrs else "blockquote", "blocks": [paragraph]})
			self._write(paragraph["text"])
		elif tag == "tg-document":
			assert attrs["src"].startswith("tg://document?id="), attrs
			self._add({"type": "document", "document": {"file_id": "x", "file_unique_id": "x"}})
		elif tag == "ul":
			self.items = self._add({"type": "list", "items": []})["items"]
		elif tag == "li":
			assert self.stack[-2] == "ul"
			self.count += 1
			block = {"type": "paragraph", "text": []}
			self.items.append({"label": "•", "blocks": [block]})
			self._write(block["text"])
		elif tag == "table":
			self.cells = self._add({"type": "table", "cells": []})["cells"]
		elif tag == "tr":
			assert self.stack[-2] == "table"
			self.count += 1
			self.cells.append([])
		elif tag in ("td", "th"):
			assert self.stack[-2] == "tr" and attrs.get("align") == "left", attrs
			cell = {"text": [], "align": "left", "valign": "middle"}
			if tag == "th":
				cell["is_header"] = True
			self.cells[-1].append(cell)
			self._write(cell["text"])
		elif tag == "details":
			self.into.append(self._add({"type": "details", "summary": [], "blocks": [], **({"is_open": True} if "open" in attrs else {})})["blocks"])
		elif tag == "summary":
			assert self.stack[-2] == "details"
			self._write(self.into[-2][-1]["summary"])
		elif tag == "hr":
			self.stack.pop()
			self._add({"type": "divider"})
		elif tag == "br":
			self.stack.pop()
			assert self.writing and "pre" not in self.stack, "a break out of any text"
			self.writing[-1].append("\n")
			self.in_line = False
		elif tag == "code" and self.stack[-2:-1] == ["pre"] and "class" in attrs:
			# Of the block, and not a part of its text.
			assert attrs["class"].startswith("language-"), attrs
			self.last_pre["language"] = attrs["class"][len("language-"):]
			self.writing.append(self.writing[-1])
		else:
			assert tag in self.INLINE, f"<{tag}> is not known here"
			assert self.writing, f"<{tag}> out of any text"
			node = {"type": self.INLINE[tag], "text": []}
			if tag == "a":
				node["url"] = attrs["href"]
			if tag == "tg-time":
				node.update(unix_time=int(attrs["unix"]), date_time_format=attrs["format"])
			self.writing[-1].append(node)
			self.writing.append(node["text"])

	def handle_startendtag(self, tag, attrs):
		self.handle_starttag(tag, attrs)

	def handle_endtag(self, tag):
		assert self.stack and self.stack[-1] == tag, f"</{tag}> closes nothing: {self.stack}"
		self.stack.pop()
		if tag == "tg-button":
			assert self.button["text"].strip(), "a button with no text"
			if self.stack[-1] == "tg-button-row":
				self.row.append(self.button)
			else:
				self.writing[-1].append({"type": "button", "button": self.button})
				self.in_line = True
			self.button = None
		elif tag == "tg-button-row":
			assert 1 <= len(self.row) <= 8, self.row
		elif tag == "ul":
			assert self.items, "a list with nothing in it"
		elif tag == "table":
			assert self.cells and all(self.cells), "a table with nothing in it"
		elif tag == "details":
			assert self.into.pop(), "nothing to unfold"
		elif tag not in ("tr", "tg-document"):
			written = self.writing.pop()
			if tag == "tg-time":
				assert 1 <= len("".join(written)) <= 31, f"RICH_MESSAGE_DATE_TOO_LONG: {written}"
			assert tag in self.INLINE or tag == "td" or any(part != "\n" for part in written), f"<{tag}> with no text"

	def handle_data(self, data):
		if self.button is not None:
			self.button["text"] += data
			return
		assert self.writing, f"text out of any block: {data!r}"
		if "pre" not in self.stack:
			assert "\n" not in data and "  " not in data, f"spaces that would be lost: {data!r}"
			assert self.in_line or not data.startswith(" "), f"an indentation that would be lost: {data!r}"
		self.in_line = True
		self.writing[-1].append(data)
