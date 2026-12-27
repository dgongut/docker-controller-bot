"""
Fragments of the bot's messages that depend only on what they show.

Versions from and to, a container's line in a list of updates, the hosts
those lists are grouped under, the comparison's notes about versions, a
block of log lines, an exit code with the signal it stands for; and what the
messages are laid out with: titles, lists, tables, parts that unfold. Pure
functions of their arguments — and of the language and the configured
hosts — so they are tested without a bot and reused by every message
that shows the same thing, instead of each writing its own.
"""

import html
import re
import signal
import time
from datetime import datetime

import requests

import buttons
import host_registry
from docker_update import is_major_upgrade
from i18n import get_text
from logger import debug

# ============================================================================
# LAYOUT
# ============================================================================
#
# Tags of Telegram's rich messages, for the text of any message: buttons.py
# sends it rich when it has one of these, and has a plain form for each. Their
# contents are HTML already, so what comes from outside goes in escaped. An
# item or a row is always one line, the breaks inside it being a <br>: a list
# or a table too long for one message is cut between two of them.

def title(text, level=2):
	"""A title on a line of its own: 1 for the bot's own name, 2 for a message, 3 for a part of one."""
	return f"<h{level}>{text}</h{level}>"


def bullets(items):
	return "\n".join(["<ul>"] + [f"<li>{_one_line(item)}</li>" for item in items] + ["</ul>"])


def _one_line(content):
	return str(content).replace("\n", "<br>")


def table(rows, header=None):
	"""Rows of cells. Under a header only when they do not say by themselves what they are, as two ports side by side."""
	line = lambda cells, tag: "<tr>" + "".join(f"<{tag}>{_one_line(cell)}</{tag}>" for cell in cells) + "</tr>"
	return "\n".join(["<table>"] + ([line(header, "th")] if header else []) + [line(row, "td") for row in rows] + ["</table>"])


def folded(summary, content, opened=False):
	"""A part that shows only its summary until it is tapped, or that is already `opened`."""
	return f"<details{' open' if opened else ''}><summary>{summary}</summary>\n{content}\n</details>"


def footer(text):
	return f"<footer>{text}</footer>"


# The longest text Telegram takes for a date. Not documented: with one more it
# refuses the message, rich or plain, with a DATE_TOO_LONG.
DATE_TEXT_MAX = 31


def time_ago(moment, text):
	"""
	How long ago `moment`, a Unix time, was: counted by the app of whoever
	reads it, each time it is read. `text` is for one that cannot, and all
	there is when it is too long to be a date.
	"""
	if len(text) > DATE_TEXT_MAX:
		return text
	return f'<tg-time unix="{int(moment)}" format="r">{text}</tg-time>'


# The last lines of a container that failed, shown under the notice: enough
# to read the error, short enough not to bury the chat.
EVENT_LOG_LINES = 10


EVENT_LOG_MAX_CHARS = 1500


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def plain_log(text):
	"""What a process printed, without the codes that colour it in a terminal: in a message they are only noise."""
	return _ANSI_ESCAPE.sub("", str(text or ""))


def log_excerpt(text):
	"""
	A block of log lines for a message: colours stripped, long lines cut, the
	whole kept to the end that matters — the error is last — and escaped.
	None when nothing is left.
	"""
	lines = [line.rstrip() for line in plain_log(text).splitlines()]
	lines = [line if len(line) <= 300 else line[:300] + "…" for line in lines if line.strip()]
	if not lines:
		return None
	excerpt = "\n".join(lines[-EVENT_LOG_LINES:])
	if len(excerpt) > EVENT_LOG_MAX_CHARS:
		excerpt = "…" + excerpt[-EVENT_LOG_MAX_CHARS:]
	return f"<pre>{html.escape(excerpt)}</pre>"


def day_and_time(moment, now=None):
	"""
	When something happens or happened, as people say it: today, tomorrow or
	yesterday with the time, and otherwise the date as /info writes them.
	"""
	days = (moment.date() - (now or datetime.now()).date()).days
	key = {0: "day_today", 1: "day_tomorrow", -1: "day_yesterday"}.get(days)
	return get_text(key, moment.strftime("%H:%M")) if key else moment.strftime("%Y-%m-%d %H:%M")


_CRON_ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *"}


def describe_cron(cron):
	"""A cron in words, for the ones people write: "cada lunes a las 03:00". None for any other."""
	fields = _CRON_ALIASES.get(cron, str(cron)).split()
	if len(fields) != 5 or fields[3] != "*":
		return None
	minute, hour, day, _month, weekday = fields
	every = lambda field, whole: next((int(n) for n in re.findall(r"^\*/([1-9]\d?)$", field) if int(n) > 1 and whole % int(n) == 0), None)
	if hour == day == weekday == "*":
		if every(minute, 60):
			return get_text("cron_minutes", every(minute, 60))
		if not re.fullmatch(r"[0-9]+", minute):
			return None
		hourly = get_text("schedule_every_hour")
		return get_text("cron_hourly", int(minute)) if int(minute) else hourly[0].lower() + hourly[1:]
	if day == weekday == "*" and re.fullmatch("0+", minute) and every(hour, 24):
		return get_text("cron_hours", every(hour, 24))
	if not re.fullmatch(r"[0-9]+", minute) or not re.fullmatch(r"[0-9]+", hour):
		return None
	at = f"{int(hour):02d}:{int(minute):02d}"
	if day == weekday == "*":
		return get_text("cron_daily", at)
	if day == "*" and re.fullmatch("[0-7]", weekday):
		return get_text("cron_weekly", get_text(f"weekday_{int(weekday) % 7}"), at)
	if weekday == "*" and re.fullmatch(r"[0-9]+", day):
		return get_text("cron_monthly", int(day), at)
	return None


def _telegram_width(char):
	"""How many of Telegram's characters `char` is: it counts in UTF-16, where an emoji is two."""
	return 2 if ord(char) > 0xFFFF else 1


def telegram_head(text, limit):
	"""
	The start of `text` that fits in `limit` of Telegram's characters.

	Cut at Python's, a text full of emoji went past the 4096 a message takes
	and Telegram refused all of it.
	"""
	units = 0
	for end, char in enumerate(text):
		units += _telegram_width(char)
		if units > limit:
			return text[:end]
	return text


def telegram_tail(text, limit):
	"""
	The end of `text` that fits in `limit` of Telegram's characters, from the
	start of a line, so the top of a log window is not half of one —unless
	there is only the one.
	"""
	units = 0
	start = len(text)
	while start > 0:
		units += _telegram_width(text[start - 1])
		if units > limit:
			break
		start -= 1
	tail = text[start:]
	# Not counting the one it ends with: cut there, nothing was left of a last
	# line that did not fit whole.
	if start > 0 and text[start - 1] != "\n" and "\n" in tail.rstrip("\n"):
		tail = tail[tail.index("\n") + 1:]
	return tail


def describe_exit_code(code):
	"""
	An exit code, with the signal it means when it means one: 137 is SIGKILL,
	139 a segmentation fault — the number alone tells most people nothing.
	"""
	try:
		number = int(code)
	except (TypeError, ValueError):
		return html.escape(str(code))
	if 128 < number < 160:
		try:
			return f"{number} ({signal.Signals(number - 128).name})"
		except ValueError:
			pass
	return str(number)


def image_age(days):
	"""How old an image is, in words; "" when its date is unknown."""
	if days is None or days < 0:
		return ""
	if days == 0:
		return get_text('update_age_today')
	if days == 1:
		return get_text('update_age_yesterday')
	return get_text('update_age_days', str(days))


def comparison_body(comparison):
	"""
	What the comparison before an update or a tag change says, under the
	container's name: a table with the version step, how old the new image is
	and how much its size changes; the warning of a major version; and where to
	read more. What it used to say besides — both images' tags, dates, sizes
	and digests, and the project's description — is the same every time or
	nothing anyone compares by eye, and made it a screen long.

	The versions go one under the other when they are long, as everywhere
	else. Without versions the tags stand in when they change, which only a
	tag change does: `latest → latest` would say nothing.
	"""
	e = html.escape
	old, new = comparison.get('current_version'), comparison.get('new_version')
	old_tag, new_tag = comparison.get('current_tag'), comparison.get('new_tag')
	if comparison.get('current_digest') == comparison.get('new_digest'):
		return (f"🏷️ {e(str(old_tag))} → {e(str(new_tag))}"
				f"\n{get_text('update_same_image')}")
	rows = []
	if old or new:
		rows.append((get_text('update_version'), version_lines(old, new).lstrip("\n")))
	elif old_tag != new_tag:
		rows.append(("Tag", f"{e(str(old_tag))} → <b>{e(str(new_tag))}</b>"))
	age = image_age(comparison.get('new_age_days'))
	if age:
		created_at = comparison.get('new_created_at')
		rows.append((get_text('update_published'), time_ago(created_at, age) if created_at else age))
	if comparison.get('size_delta'):
		rows.append((get_text('info_size'), e(comparison['size_diff'])))
	lines = [table(rows)] if rows else []
	if old and new and old != new and is_major_upgrade(old, new):
		lines.append(get_text('update_major_short'))
	links = []
	if comparison.get('release_notes_url'):
		url = comparison['release_notes_url']
		key = 'info_releases' if url.endswith("/releases") else 'info_release_notes'
		links.append(f"📋 <a href=\"{e(url, quote=True)}\">{get_text(key)}</a>")
	if comparison.get('registry_url'):
		links.append(f"🔗 <a href=\"{e(comparison['registry_url'], quote=True)}\">"
					f"{e(comparison.get('registry_name') or comparison['registry_url'])}</a>")
	if links:
		lines.append(" · ".join(links))
	return "\n".join(lines)


def release_notes_url(source, version):
	"""
	The page of a release on GitHub, from the repository an image names as its
	source; or its list of releases when the version has no page of its own;
	or None when the source is not on GitHub.

	Checked, because the tag is not always the version as the image writes
	it: `3.2.4` may be released as `v3.2.4`, and a link that 404s is worse
	than the list.
	"""
	match = re.match(r"https?://github\.com/([^/\s]+)/([^/\s#?]+)", str(source or ""))
	if not match:
		return None
	owner, repository = match.group(1), match.group(2)
	if repository.endswith(".git"):
		repository = repository[:-len(".git")]
	base = f"https://github.com/{owner}/{repository}"
	if version:
		candidates = [version] + ([version[1:]] if version.startswith("v") else [f"v{version}"])
		for tag in candidates:
			url = f"{base}/releases/tag/{tag}"
			try:
				if requests.head(url, timeout=5, allow_redirects=True).status_code == 200:
					return url
			except Exception as e:
				debug(f"Could not check {url}: {e}")
				break
	return f"{base}/releases"


def format_versions(old, new):
	"""
	`old → new` for a message, or as much of it as is known; "" for nothing.

	The same version on both sides is a rebuild of it — nginx:latest again
	with a patched base — and reads as just that version.
	"""
	old, new = (html.escape(v) if v else None for v in (old, new))
	if old and new and old != new:
		return f"{old} → <b>{new}</b>"
	return old or new or ""


# Two versions longer than this together go one under the other: side by
# side, linuxserver's `1.43.4.10903-e5521bd8c-ls326 → …-ls327` wrapped into a
# line nobody could read on a phone.
VERSION_STACK_THRESHOLD = 24


def version_lines(old, new):
	"""
	The versions under a line: `old → new` on one line when they are short,
	the old one, an arrow and the new one on three when they are not; ""
	when the image says nothing.
	"""
	if old and new and old != new and len(old) + len(new) > VERSION_STACK_THRESHOLD:
		return f"\n{html.escape(old)}\n↓\n<b>{html.escape(new)}</b>"
	text = format_versions(old, new)
	return f"\n{text}" if text else ""


def container_line(name, old=None, new=None, opens=None):
	"""
	One container in a list of updates: its name, and its versions or "".
	The host is what it goes under; see by_host. `opens` is what tapping the
	name sends, for one that opens something.
	"""
	return buttons.link(name, opens) if opens else html.escape(str(name)), version_lines(old, new).lstrip("\n")


def by_host(entries, rows=None):
	"""
	(host_id, container_line) pairs, each container under its host — or with
	nothing over them with a single host, where there is no host to speak of.
	In the order given: the lists are already walked host by host.

	With the bot left with one host, a list from before may still have two: then
	each is said.

	A table, with no header: a name and two versions say what they are. Only
	the names when no version is known. The host in bold, not as a title: it
	goes under the one that says what the list is, and has to look less.

	`rows` are the buttons that go under the containers of each host, by host.
	"""
	rows = rows or {}
	groups = {}
	for host_id, line in entries:
		groups.setdefault(host_id, []).append(line)
	blocks = []
	hosts = dict.fromkeys([*groups, *rows])
	unsaid = host_registry.is_single_host() and len(hosts) < 2
	for host_id in hosts:
		lines = groups.get(host_id, [])
		names = [f"<b>{name}</b>" for name, _versions in lines]
		shown = (table(lines) if any(versions for _name, versions in lines)
				else bullets(names) if len(names) > 1 else "".join(names))
		host = "" if unsaid else f"🖥️ <b>{html.escape(host_registry.alias(host_id))}</b>"
		blocks.append("\n".join(filter(None, (host, shown, rows.get(host_id)))))
	return "\n\n".join(blocks)


# How many networks, ports or mounts /info lists before saying how many more:
# a container with dozens would push the message past Telegram's limit.
INFO_LIST_LIMIT = 8


def human_bytes(num):
	"""
	1536 → "1.5 KiB". Binary, like `docker stats` and Docker's own limits: an
	8m memory limit read in decimal units came out as "8.4 MB".
	"""
	num = float(num or 0)
	for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
		if abs(num) < 1024 or unit == "TiB":
			return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
		num /= 1024.0


def human_duration(seconds):
	"""The largest unit that says how long, in the user's language: "3 días", "25 min"."""
	seconds = max(0, int(seconds))
	units = ((86400, "info_day", "info_days"), (3600, "info_hour", "info_hours"),
				(60, "info_minute", "info_minutes"), (1, "info_second", "info_seconds"))
	for size, one, many in units:
		if seconds >= size or size == 1:
			count = seconds // size
			return get_text(one if count == 1 else many, count)


def _capped(items, render):
	"""Rendered lines for a list, cut at INFO_LIST_LIMIT with a count of the rest."""
	lines = [render(item) for item in items[:INFO_LIST_LIMIT]]
	if len(items) > INFO_LIST_LIMIT:
		lines.append(get_text('info_more', len(items) - INFO_LIST_LIMIT))
	return lines


def _code(value):
	return f"<code>{html.escape(str(value))}</code>"


def _join(parts):
	return " · ".join(part for part in parts if part)


def render_container_info(info):
	"""
	The /info message, from what core gathered about a container.

	In the order someone looking at a container asks: is it up, is there
	anything newer, what does it use, where is it reachable. The rest —the
	image, its networks, what it keeps, what it is part of— unfolds. A part
	that has nothing to say is left out rather than shown empty.
	"""
	e = lambda value: html.escape(str(value))
	now = time.time()

	def named(kind, name, plain=e):
		"""Another container by its name, or by its service's, which opens its own /info when it is known which one it is."""
		ref = ((info.get("refs") or {}).get(kind) or {}).get(name)
		return buttons.link(name, f"open|{ref[0]}") if ref else plain(name)

	# State
	status = info["status"]
	emoji, key = {"running": ("🟢", "info_running"), "paused": ("🟠", "info_paused"),
					"restarting": ("🟡", "info_restarting"), "created": ("🔵", "info_created")
					}.get(status, ("🔴", "info_stopped"))
	if info.get("own"):
		emoji = "👑"
	state = f"<b>{get_text(key)}</b>"
	if info.get("since_at"):
		state += " · " + time_ago(info["since_at"], get_text("info_ago", human_duration(now - info["since_at"])))
	parts = [title(f"{emoji} {e(info['name'])}"),
				_join([f"🖥️ <b>{e(info['host'])}</b>" if info.get("host") else "", state])]
	if status not in ("running", "paused", "restarting", "created"):
		code = f"{get_text('info_exit_code')} <b>{e(info['exit_code_text'])}</b>" if info.get("exit_code_text") is not None else ""
		if info.get("oom"):
			parts.append(_join([f"💥 {get_text('info_oom')}", code]))
		elif code:
			parts.append(code[0].upper() + code[1:])
	health = {"healthy": f"💚 {get_text('health_healthy')}", "unhealthy": f"💔 {get_text('health_unhealthy')}",
				"starting": f"🟡 {get_text('health_starting')}"}.get(info.get("health"))
	parts.append(_join([health, f"🔁 {get_text('info_restarts', info.get('restarts', 0))}"]))
	if info.get("restart_policy"):
		parts.append(f"🔄 {get_text('info_restart_policy')}: {e(info['restart_policy'])}")

	# Pending update
	if info.get("has_update"):
		parts.append(title(f"⬆️ {get_text('info_update_available')}", 3) + version_lines(*(info.get("update_versions") or (None, None))))

	# Resources
	rows = []
	stats = info.get("stats")
	if stats:
		cpu = f"{stats['cpu']:.1f}%"
		if info.get("cpu_limit"):
			cpu += f" ({get_text('info_limit')}: {info['cpu_limit']:g} CPU)"
		rows.append(("CPU", cpu))
		if stats.get("memory") is not None:
			ram = human_bytes(stats["memory"])
			if stats.get("memory_limit"):
				ram += f" / {human_bytes(stats['memory_limit'])} ({stats['memory'] / stats['memory_limit'] * 100:.0f}%)"
			rows.append(("RAM", ram))
		if stats.get("rx") is not None:
			rows.append((get_text("info_network_io"), f"↓ {human_bytes(stats['rx'])} · ↑ {human_bytes(stats['tx'])}"))
		if stats.get("read") is not None:
			rows.append((get_text("info_disk"), f"{human_bytes(stats['read'])} {get_text('info_read')} · {human_bytes(stats['write'])} {get_text('info_written')}"))
		if stats.get("pids"):
			rows.append((get_text("info_processes"), stats["pids"]))
	elif info.get("cpu_limit") or info.get("memory_limit"):
		no_limit = get_text("info_no_limit")
		rows += [("CPU", f"{get_text('info_limit')}: {info['cpu_limit']:g}" if info.get("cpu_limit") else no_limit),
					("RAM", f"{get_text('info_limit')}: {human_bytes(info['memory_limit'])}" if info.get("memory_limit") else no_limit)]
	if info.get("gpu"):
		rows.append((f"🎮 {get_text('info_gpu')}", e(info["gpu"])))
	resources = [table(rows)] if rows else []
	if info.get("privileged"):
		resources.append(f"⚠️ {get_text('info_privileged')}")
	elif info.get("all_capabilities"):
		resources.append(f"⚠️ {get_text('info_all_capabilities')}")
	if resources:
		parts += [title(f"📊 {get_text('info_resources')}", 3)] + resources

	# Where it is reachable
	ports = info.get("ports") or []
	if ports:
		shown = ", ".join(_code(p) for p in ports[:INFO_LIST_LIMIT])
		if len(ports) > INFO_LIST_LIMIT:
			shown += f" {get_text('info_more', len(ports) - INFO_LIST_LIMIT)}"
		parts += [title(f"🔌 {get_text('ports')}", 3), shown]

	# Image
	image = [(get_text("project_name"), _code(info["image"]))]
	if info.get("version"):
		image.append((get_text("update_version"), e(info["version"])))
	if info.get("image_created"):
		image.append((get_text("update_created"), e(info["image_created"])))
	if info.get("image_size"):
		image.append((get_text("info_size"), e(info["image_size"])))
	if info.get("foreign_platform"):
		image.append((get_text("info_architecture"), get_text("info_architecture_foreign", e(info["foreign_platform"]), e(info["host_architecture"]))))
	if info.get("image_digest"):
		image.append(("ID", _code(info["image_digest"])))
	links = []
	if info.get("release_notes_url"):
		# The page of this version when there is one; otherwise the list of
		# releases, and the text has to say that is what it is.
		key = 'info_releases' if info['release_notes_url'].endswith("/releases") else 'info_release_notes'
		links.append(f"📋 <a href=\"{html.escape(info['release_notes_url'], quote=True)}\">{get_text(key)}</a>")
	if info.get("registry_url"):
		links.append(f"🔗 <a href=\"{html.escape(info['registry_url'], quote=True)}\">{e(info.get('registry_name') or info['registry_url'])}</a>")
	copy = buttons.copy_button(get_text("button_copy_image"), info["image"])
	parts.append(folded(f"🏷️ {get_text('info_image')}", "\n".join(filter(None, (
		table(image), _join(links), buttons.row([copy]) if copy else "")))))

	# Network
	network = []
	if info.get("network_of"):
		network.append(f"🔒 {get_text('info_uses_network_of')}: {named('containers', info['network_of'], _code)}")
	elif info.get("network_mode"):
		network.append(_code(info["network_mode"]))
	network += _capped(info.get("networks") or [], lambda n: f"{e(n[0])}: {_code(n[1])}" if n[1] else e(n[0]))
	if info.get("shared_by"):
		network.append(f"🔒 {get_text('info_network_shared_by')}: " + ", ".join(named("containers", n) for n in info["shared_by"]))
	if network:
		parts.append(folded(f"🌐 {get_text('info_network')}", bullets(network)))

	# Storage
	mounts = info.get("mounts") or []
	if mounts:
		shown = table((_code(source), _code(target) + (f" ({get_text('info_read_only')})" if read_only else ""))
						for source, target, read_only in mounts[:INFO_LIST_LIMIT])
		if len(mounts) > INFO_LIST_LIMIT:
			shown += f"\n{get_text('info_more', len(mounts) - INFO_LIST_LIMIT)}"
		parts.append(folded(f"💽 {get_text('info_storage')}", shown))

	# Compose
	if info.get("compose_project"):
		compose = [get_text('info_compose_project', f"<b>{e(info['compose_project'])}</b>", f"<b>{e(info.get('compose_service') or '?')}</b>")]
		for key, names in (("info_depends_on", info.get("depends_on")), ("info_dependents", info.get("dependents"))):
			if names:
				compose.append(f"{get_text(key)}: " + ", ".join(named("services", name) for name in names))
		parts.append(folded("🧩 Compose", bullets(compose)))

	# What the bot does with it on a schedule. What it does with a new version
	# is not here but on the button below the message, which can also change
	# it: said in both places, it was read twice, the way /settings used to be.
	if info.get("schedules"):
		parts.append(folded(f"⏰ {get_text('info_schedule')}", bullets(f"{e(name)} · {describe_cron(cron) or _code(cron)}" for name, cron in info["schedules"])))

	last_check = ""
	if info.get("update_mode") != "ignore" and info.get("last_check_at") is not None:
		at = info["last_check_at"]
		last_check = f"🕐 {get_text('info_last_check')}: {time_ago(at, get_text('info_ago', human_duration(now - at)))}"
	parts.append(footer("<br>".join(filter(None, (
		_join([f"🆔 {_code(info['short_id'])}", get_text('info_container_created', e(info['created'])) if info.get("created") else ""]), last_check)))))
	return "\n".join(parts)
