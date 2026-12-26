"""
The screens of the bot that show in the README, for readme_images.sh.

Out of the bot's own code, over the harness of the tests, so an image says what
the bot says. What is made up is what it talks about: a few containers, their
versions and the machines they run on. Each screen goes as the HTML of a rich
message, in both languages, into a file page.html loads.
"""

import json
import os
import sys
import time
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tests"))
import harness

dcb, store, _root = harness.load_bot(env={"LANGUAGE": "ES", "BUTTON_COLUMNS": "2"})
import buttons
import docker
import formatting
import host_registry
import schedules
from docker_compose_manager import ComposeProjectInfo

NOW = time.time()
LOCAL, NAS, PAUSED = "h_local", "h_nas", "h_pi"

# What is written by whoever uses the bot, which no locale has.
WORDS = {
	"es": {LOCAL: "casa", NAS: "nas", PAUSED: "taller", "backup": "Copia nocturna", "prune": "Limpiar imágenes"},
	"en": {LOCAL: "home", NAS: "nas", PAUSED: "garage", "backup": "Nightly backup", "prune": "Clean up images"},
}


def container(name, project=None, status="running", health=None):
	fake = MagicMock(status=status, id=f"{abs(hash(name)) % 0xfffffffff:09x}")
	fake.name = name
	fake.labels = {"com.docker.compose.project": project, "com.docker.compose.service": name} if project else {}
	fake.attrs = {"Config": {"Image": f"{name}:latest"},
					"State": {"Status": status, **({"Health": {"Status": health}} if health else {})}}
	return fake


FLEET = [
	container("docker-controller-bot"),
	container("immich-server", "immich", health="healthy"),
	container("machine-learning", "immich", health="healthy"),
	container("postgres", "immich", health="healthy"),
	container("redis", "immich", health="healthy"),
	container("nextcloud", "nextcloud"),
	container("mariadb", "nextcloud"),
	container("home-assistant"),
	container("jellyfin", health="healthy"),
	container("vaultwarden", health="healthy"),
	container("backup", status="exited"),
]
ON_THE_NAS = [container(f"nas-{number}") for number in range(24)]

UPDATES = [
	(LOCAL, "home-assistant", "2026.12.1", "2026.12.3"),
	(LOCAL, "jellyfin", "10.11.4", "10.11.5"),
	(NAS, "grafana", "12.3.0", "12.3.1"),
	(NAS, "traefik", "3.6.4", "3.6.5"),
]

UPDATE_MODES = {"jellyfin": "auto", "vaultwarden": "auto", "postgres": "ignore", "mariadb": "ignore"}
NOTIFICATION_LEVELS = {"backup": "problems", "redis": "problems", "postgres": "problems", "machine-learning": "none"}


class standing_in:
	"""Replaces attributes of the core for as long as it lasts."""

	def __init__(self, **values):
		self.values = values

	def __enter__(self):
		self.saved = {name: getattr(dcb, name) for name in self.values}
		vars(dcb).update(self.values)

	def __exit__(self, *exc):
		vars(dcb).update(self.saved)


def use_hosts(words, *ids):
	urls = {LOCAL: "unix:///var/run/docker.sock", NAS: "ssh://nas", PAUSED: "ssh://pi"}
	docker.DockerClient = lambda *args, **kwargs: MagicMock()
	store.set("hosts", [{"id": host, "alias": words[host], "url": urls[host], **({"local": True} if host == LOCAL else {}),
							**({"paused": True} if host == PAUSED else {})} for host in ids])
	host_registry.reset()


def found_updates(updates):
	"""Notes them as pending, and gives them as the list of /updateall takes them."""
	for host, name, old, new in updates:
		dcb.save_container_update_status(f"{name}:latest", name, True, host, versions=(old, new))
	return [(dcb.make_ref(host, f"{number:05x}"), name) for number, (host, name, _old, _new) in enumerate(updates)]


def updates_list(updates, ticked=0):
	pairs = found_updates(updates)
	return dcb.available_updates_text(pairs), dcb.build_generic_keyboard(pairs, {ref for ref, _name in pairs[:ticked]}, None, "Update")


def updated(updates):
	return (dcb.get_text("updated_batch", len(updates), len(updates)) + "\n"
			+ formatting.by_host([(host, formatting.container_line(name, old, new)) for host, name, old, new in updates]))


def crash_and_start():
	"""The notices of a container that failed three minutes ago, and of its start."""
	told = []
	log = (f"[{time.strftime('%m-%d')} 09:38:02] Connecting to nas:/backup\n"
			"ssh: connect to host nas port 22: No route to host\nFatal: unable to open repository")
	event = lambda action, at, **attributes: {
		"Type": "container", "Action": action, "timeNano": int(at) * 10**9,
		"Actor": {"ID": "abc12def", "Attributes": {"name": "backup", **attributes}}}
	with standing_in(is_muted=lambda: False,
						send_message_to_notification_channel=lambda message=None, reply_markup=None, **kw: told.append((message, reply_markup))):
		monitor = dcb.DockerEventMonitor(LOCAL)
		monitor._inspect = lambda container_id: MagicMock(attrs={"State": {}}, logs=lambda **kw: log.encode())
		# As one that comes late: otherwise it is told as if it were now.
		monitor._replaying_before = NOW
		monitor._handle_event(event("die", NOW - 180, exitCode="1"))
		monitor._handle_event(event("start", NOW))
	return told


def container_info(words):
	gib = 2**30
	info = {
		"name": "jellyfin", "host": words[LOCAL], "status": "running", "health": "healthy", "restarts": 0, "restart_policy": "unless-stopped",
		"since_at": NOW - 6 * 86400 - 900, "created": time.strftime("%Y-%m-%d 21:14", time.localtime(NOW - 24 * 86400)), "short_id": "4be1c09a7d52",
		"image": "jellyfin/jellyfin:latest", "version": "10.11.4", "has_update": True, "update_versions": ("10.11.4", "10.11.5"),
		"last_check_at": NOW - 42 * 60, "memory_limit": 4 * gib,
		"stats": {"cpu": 3.4, "memory": 612 * 2**20, "memory_limit": 4 * gib, "rx": 1.8 * gib, "tx": 46.2 * gib, "pids": 41},
		"ports": ["8096 → 8096/tcp"], "networks": [("media", "172.20.0.4")], "mounts": [("/srv/jellyfin", "/config", False)],
	}
	markup = dcb.info_markup(dcb.make_ref(LOCAL, info["short_id"]), True, False, (None, None, "auto"), ("problems", None, "none"),
								image=info["image"], status=info["status"])
	return formatting.render_container_info(info), markup


def sent_by(send, *args, **kwargs):
	"""The message a function sends, as (text, buttons)."""
	sent = []
	with standing_in(send_message=lambda message=None, reply_markup=None, **kw: sent.append((message, reply_markup)) or MagicMock(message_id=1),
						leave_message=lambda *a, **kw: None):
		send(*args, **kwargs)
	return sent[-1]


def project_menu():
	project = [one for one in FLEET if one.labels.get("com.docker.compose.project") == "immich"]
	with standing_in(project_on=lambda host, name: ComposeProjectInfo(name, project)):
		markup, text = dcb.build_project_level2_menu("Stop", "immich", 1, 1, host_id=LOCAL)
	return text, markup


def scheduled_task(words):
	for task in dcb.schedule_manager.all():
		dcb.schedule_manager.delete(task["id"])
	dcb.schedule_manager.add({"name": words["backup"], "cron": "0 3 * * *", "action": "run", "container": "backup", "host": LOCAL, "enabled": True})
	task = dcb.schedule_manager.all()[0]
	schedules.record_run(task["id"], "ok")
	runs = store.state_get("schedule_runs")
	# At three, for a clock that says 9:41.
	runs[str(task["id"])]["at"] = NOW - 6.7 * 3600
	store.state_set("schedule_runs", runs)
	return sent_by(schedules.send_task, task)


def when_to_run(words, *picked):
	return sent_by(schedules.ask, 1, {"task": {"name": words["prune"]}, "asking": "cron", "when": list(picked)})


def per_container(kind):
	for name, mode in UPDATE_MODES.items():
		store.set_container_update_mode(LOCAL, name, mode)
	for name, level in NOTIFICATION_LEVELS.items():
		store.set_container_notification_level(LOCAL, name, level)
	try:
		return dcb.build_settings_containers_list({"host": LOCAL, "kind": kind, "page": 0, "several_hosts": False,
													"items": dcb.container_list_items(FLEET[1:])})
	finally:
		store.forget_host_containers(LOCAL)


def screens(language):
	words = WORDS[language]
	store.set("bot.language", language.upper())
	shown = {}

	# With a single machine, which the bot then does not mention.
	use_hosts(words, LOCAL)
	shown["updates_one_host"] = updates_list(UPDATES[:2])
	shown["list"] = (dcb.display_containers(FLEET, LOCAL),)
	shown["crash"], shown["started"] = crash_and_start()
	shown["stop"] = sent_by(dcb._send_picker_for_host, {"id": LOCAL}, FLEET, "Stop")
	shown["project"] = project_menu()
	shown["task"] = scheduled_task(words)
	shown["when"] = when_to_run(words)
	shown["hour"] = when_to_run(words, "day")
	shown["each_updates"] = per_container("updates")
	shown["each_notifications"] = per_container("notifications")

	# And with several.
	use_hosts(words, LOCAL, NAS, PAUSED)
	shown["updates"] = updates_list(UPDATES, ticked=2)
	shown["updated"] = (updated(UPDATES[:2]),)
	shown["info"] = container_info(words)
	with standing_in(hosts_with_containers=lambda *a, **kw: [({"id": LOCAL}, None, FLEET), ({"id": NAS}, None, ON_THE_NAS)],
						containers_by_host=lambda: {LOCAL: len(FLEET), NAS: len(ON_THE_NAS)}):
		shown["start"] = dcb.build_start_menu()
		shown["hosts"] = dcb.build_settings_hosts()
	return {name: buttons.rich_html(*screen) for name, screen in shown.items()}


with open(sys.argv[1], "w", encoding="utf-8") as output:
	data = {"now": NOW, "screens": {language: screens(language) for language in WORDS}}
	output.write(f"window.DATA = {json.dumps(data, ensure_ascii=False)};\n")
