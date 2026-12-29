"""
Every button of every screen, pressed.

Not what each screen says, which is in the tests of each, but what becomes of
the chat when it is used: that pressing paints the message pressed instead of
sending another, that Back goes back to what was there, and that no button is
met with silence. One at a time each looks right, and the ones that did not
were found by hand, months later.

It starts from the commands, on a fake Docker, and goes down through whatever
each press shows, with everything as it was before every one of them. A button
is pressed once per screen it is on, whichever the container it is of.

Then again with what it is about failing since it was sent: its host down, its
container deleted or recreated, Docker answering with an error.
"""

import contextlib
import copy
import json
import re
import threading
import time

import docker.errors
import requests

import test_buttons as t

dcb, store = t.dcb, t.store

COMMANDS = ("/start", "/list", "/run", "/stop", "/restart", "/delete", "/exec", "/checkupdate", "/updateall", "/changetag",
			"/logs", "/logfile", "/compose", "/info", "/ports", "/prune", "/mute", "/schedule", "/settings", "/version")

# How many presses away from a command it goes.
DEPTH = 4

# The buttons that send a message, and why. Any other paints the one pressed.
SENDS = {
	# How it went with a container is told at the end of the chat, as a notice.
	"run", "stop", "restart", "act", "runWholeProject", "stopWholeProject", "restartWholeProject", "schedRun", "schedMenuRun",
	# The result of an update, which is a new message with its sound.
	"update", "updateTicked", "updateAsked", "changeTag",
}

# The buttons after which Back does not lead to the screen they were on,
# because it is not there any more, or not like that: they do something.
CHANGES = SENDS | {
	"delete", "deleteWholeProject", "prune", "checkUpdate", "checkUpdateWholeProject", "pickAll", "mute",
	"schedDeleteYes", "schedAnswer", "schedWhen", "schedSwitch", "schedMenuSwitch",
	"settingsSetLanguage", "settingsSetColumns", "settingsToggle", "settingsClearChannel", "settingsUpdateEvery",
	"settingsUpdateIntervalSet", "settingsUpdateTimeToggle", "ctrToggle",
	"settingsHostPause", "settingsHostRemoveConfirm", "infoSetUpdates", "infoSetNotifications",
	"toggleUpdate", "toggleUpdateAll", "selectAllUpdates",
}

# The ones that choose what may be chosen already, or read again a log with
# nothing new: then nothing changes.
SAME_AGAIN = {"logsFollow", "settingsUpdateEvery", "settingsSetLanguage", "settingsSetColumns"}

# The threads that finish what a button starts.
WORKERS = ("order-", "check-all", "exec-", "logs-")

# What a button names that changes from one container, host, task or hour to
# the next. Not the bot's own host, which offers less than the others.
_NAMES = re.compile(r"h_\w+:[0-9a-f]+|h_(?!local)\w+|\b[0-9a-f]{8}\b|\bh?\d+\b|\b[A-Z]{2}\b")


def _kind(data):
	return _NAMES.sub("#", data)


def _callback(data):
	return data.split("|")[0]


class _Dockers(t._Machine):
	"""One with what every command has something to offer for."""
	_version = "1.52"

	def __init__(self):
		super().__init__(("web", "running", ""), ("dns", "exited", ""), ("paus", "paused", ""), ("m-web", "running", "m/web"), ("m-db", "running", "m/db"))


@contextlib.contextmanager
def _nothing_outside():
	"""Without a registry, a release to look for nor a report to send: there is an update for two, and it works."""
	pending = ("web", "m-web")
	fakes = {
		"update_available": lambda container, host_id=None: container.name in pending,
		"registry_update": lambda client, host_id, container, image, pulled: (container.name in pending, ("1.0", "1.1")),
		"runs_latest_image": lambda *a: False,
		"perform_container_update": lambda ref, name, **kw: dcb.UpdateOutcome(True, "", "1.0", "1.1", ref=ref),
		"get_image_comparison": lambda *a, **kw: {},
		"comparison_message": lambda ref, name, comparison: f"¿{name}?",
		"get_docker_tags": lambda *a, **kw: ["latest", "1.28"],
		"register_bot_commands": lambda *a, **kw: None,
		"build_telemetry_preview": lambda: ("{}", dcb._add_navigation(t.InlineKeyboardMarkup(), "settingsTelemetry")),
	}
	kept = {name: getattr(dcb, name) for name in fakes}
	preview, prune, versions = dcb.DockerManager.prune_preview, dcb.DockerManager._prune, store.update_versions
	for name, fake in fakes.items():
		setattr(dcb, name, fake)
	dcb.DockerManager.prune_preview = lambda self, kind: dcb.Unused(["algo"], 1)
	dcb.DockerManager._prune = lambda self, collection, done_key, *a, **kw: (t.text(done_key, "1 GB"), "algo", True)
	# On a thread of its own, which would tell the next chat.
	scheduler, queue = t.schedules.scheduler, t.schedules.scheduler._queue_prune
	scheduler._queue_prune = lambda owner, task: None
	store.update_versions = lambda host_id, name: ("1.0", "1.1")
	try:
		yield
	finally:
		for name, real in kept.items():
			setattr(dcb, name, real)
		dcb.DockerManager.prune_preview, dcb.DockerManager._prune, store.update_versions = preview, prune, versions
		scheduler._queue_prune = queue


@contextlib.contextmanager
def _chat(command, path, hosts, channel):
	"""The chat after a command and what has been pressed since, always the same."""
	bot, containers = copy.deepcopy(store.get("bot")), copy.deepcopy(store.get("containers"))
	manager = dcb.schedule_manager
	store.set("bot.check_updates", True)
	store.set("bot.notification_channel", channel)
	manager._next_id = 501
	for task in ({"name": "copia", "action": "restart", "container": "web"}, {"name": "limpia", "action": "prune", "prune_type": "images"}):
		manager.add({"cron": "@daily", "host": t.HOST, **task})
	try:
		with t._Machines(**{alias: _Dockers() for alias in hosts}) as phone:
			t._ordered(command)
			for data, message_id in path:
				_press(phone, data, message_id)
			yield phone
	finally:
		for task in manager.all():
			manager.delete(task["id"])
			t.schedules.forget_run(task["id"])
		store.set("bot", bot)
		store.set("containers", containers)
		store.state_set("mute_until", 0)


def _press(phone, data, message_id):
	phone.press(data, message_id)
	deadline = time.time() + 5
	while time.time() < deadline and any(thread.name.startswith(WORKERS) for thread in threading.enumerate()):
		time.sleep(0.005)


def _screen(phone, message_id):
	"""
	What a message shows and offers, but for how long ago something was, which
	changes by itself, and the number of its own that some buttons learn after
	it is sent.
	"""
	if message_id not in phone.screen:
		return None
	return re.sub(r"\bhace \d+ \w+", "hace", phone.reads(message_id)), [re.sub(r"\|(None|9\d\d)\b", "|#", data) for data in phone.data(message_id)]


def _buttons(phone, message_id):
	"""The buttons of a message; the names in its text are not among them."""
	markup = phone.keyboard(message_id) if message_id in phone.screen else None
	return [button for row in markup.keyboard for button in row] if markup else []


def _all_pressed(hosts=("local",), channel=""):
	"""Presses everything there is. What is wrong, as readable lines, and which callbacks it pressed."""
	wrong, pressed = [], set()
	seen, ahead = set(), [(command, ()) for command in COMMANDS]
	back_label = t.text("button_back")
	toasts, errors = [], []
	real_error, dcb.error = dcb.error, errors.append
	try:
		while ahead:
			command, path = ahead.pop(0)
			with _chat(command, path, hosts, channel) as phone:
				offered = [(message_id, data) for message_id in sorted(phone.screen) for data in dict.fromkeys(phone.data(message_id))]
				shapes = {message_id: json.dumps(sorted({_kind(data) for data in phone.data(message_id)})) for message_id in phone.screen}
			for message_id, data in offered:
				key = shapes[message_id], _kind(data)
				if key in seen or data == "cerrar":
					continue
				seen.add(key)
				name = _callback(data)
				with _chat(command, path, hosts, channel) as phone:
					if data not in (phone.data(message_id) if message_id in phone.screen else ()):
						continue
					before, there = _screen(phone, message_id), set(phone.screen)
					dcb.bot.answer_callback_query = lambda *a, **kw: toasts.append(kw.get("text"))
					where = f"{' > '.join((command, *(done for done, _id in path)))} > {data}"
					goes_back = any(button.callback_data == data and button.text == back_label for button in _buttons(phone, message_id))
					del toasts[:], errors[:]
					try:
						_press(phone, data, message_id)
					except Exception as e:
						wrong.append(f"{where}: {e!r}")
						continue
					pressed.add(name)
					wrong += [f"{where}: {said}" for said in errors]
					log, after = list(phone.log), _screen(phone, message_id)
					# More than one message is how a long screen goes, and what
					# is opened from a result, or a notice, goes under it.
					if ("send", max(phone.screen, default=0)) in log and name not in SENDS and not goes_back:
						if ("delete", message_id) in log or after != before:
							wrong.append(f"{where}: sends {phone.reads()[:60]!r} instead of painting it")
					if not log and not any(toasts) and name not in SAME_AGAIN:
						wrong.append(f"{where}: nothing happens")
					if len(path) + 1 < DEPTH and phone.screen:
						last = max(phone.screen)
						shape = json.dumps(sorted({_kind(offer) for offer in phone.data(last)}))
						if ("screen", shape) not in seen:
							seen.add(("screen", shape))
							ahead.append((command, (*path, (data, message_id))))
					# On what a change left, Back is to the screen without what it said.
					if name in CHANGES or goes_back or after in (None, before) or (path and _callback(path[-1][0]) in CHANGES):
						continue
					back = next((button.callback_data for button in _buttons(phone, message_id) if button.text == back_label), None)
					if back:
						dcb._left_messages.clear()
						_press(phone, back, message_id)
						if _screen(phone, message_id) != before:
							wrong.append(f"{where} > {back}: back at {(_screen(phone, message_id) or ('nothing',))[0][:60]!r} and not at {before[0][:60]!r}")
	finally:
		dcb.error = real_error
	return wrong, pressed


def _refuses(problem):
	def refuse(*args, **kwargs):
		raise problem
	return refuse


ACTIONS = ("start", "stop", "restart", "logs", "remove_container")

def _down(machine):
	no_route = _refuses(requests.exceptions.ConnectionError("no route to host"))
	for request in ("containers", "inspect_container", *ACTIONS):
		setattr(machine, request, no_route)
	dcb.host_registry.host_status = lambda host_id, *a, **kw: (False, "no route to host")
	dcb.host_registry.status_snapshot = lambda *a, **kw: {entry["id"]: (False, "no route to host") for entry in dcb.host_registry.hosts()}

def _deleted(machine):
	machine.entries[:] = [data for data in machine.entries if data["Names"] == ["/m-db"]]

def _recreated(machine):
	for data in machine.entries:
		data["Id"] = "f" + data["Id"][1:]

def _refusing(machine):
	for request in ACTIONS:
		setattr(machine, request, _refuses(docker.errors.APIError("500 Server Error", explanation="no space left on device")))


def _all_pressed_after(fail):
	"""Presses everything there is with `fail` done to its Docker just before. What is wrong, as readable lines."""
	wrong, seen, ahead = [], set(), [(command, ()) for command in COMMANDS]
	toasts = []
	generic = t.plain(t.text("error_callback_processing"))
	status = dcb.host_registry.host_status, dcb.host_registry.status_snapshot
	while ahead:
		command, path = ahead.pop(0)
		with _chat(command, path, ("local",), "") as phone:
			message_id = phone.last
			offered, shape = list(dict.fromkeys(phone.data(message_id))), json.dumps(sorted({_kind(data) for data in phone.data(message_id)}))
		if shape in seen:
			continue
		seen.add(shape)
		for data in offered:
			if (shape, _kind(data)) in seen or data in ("cerrar", "schedCancel"):
				continue
			seen.add((shape, _kind(data)))
			if not path:
				ahead.append((command, ((data, message_id),)))
			with _chat(command, path, ("local",), "") as phone:
				dcb.bot.answer_callback_query = lambda *a, **kw: toasts.append(kw.get("text"))
				del toasts[:]
				where = f"{' > '.join((command, *(done for done, _id in path)))} > {data}"
				fail(phone.machines["h_local"])
				try:
					_press(phone, data, message_id)
				except Exception as e:
					wrong.append(f"{where}: {e!r}")
					continue
				finally:
					dcb.host_registry.host_status, dcb.host_registry.status_snapshot = status
				if any(generic in said for said in (*map(phone.reads, phone.screen), *filter(None, toasts))):
					wrong.append(f"{where}: says it failed, and not what")
				if not phone.log and not any(toasts) and _callback(data) not in SAME_AGAIN:
					wrong.append(f"{where}: nothing happens")
				if not phone.screen:
					wrong.append(f"{where}: leaves the chat empty")
	return wrong


def test_every_button_answers_when_what_it_is_about_has_failed():
	with _nothing_outside():
		wrong = [f"{fail.__name__}: {line}" for fail in (_down, _deleted, _recreated, _refusing) for line in _all_pressed_after(fail)]
	assert not wrong, "\n".join(["", *wrong])


@contextlib.contextmanager
def _slow(machine):
	"""Around what is pressed while a Docker takes its time over what it was asked last: gives whether it was asked, and what lets it go on."""
	asked, go = threading.Event(), threading.Event()
	real = {request: getattr(machine, request) for request in ("containers", "inspect_container")}
	def late(request):
		def answer(*args, **kwargs):
			if not asked.is_set():
				asked.set()
				go.wait(10)
			return real[request](*args, **kwargs)
		return answer
	for request in real:
		setattr(machine, request, late(request))
	dcb._listing_results.clear()
	try:
		yield asked, go
	finally:
		go.set()
		for request, answers in real.items():
			setattr(machine, request, answers)


def _pressed_late(phone, data, message_id, asked):
	"""Presses something on a thread of its own, and waits for its Docker to be asked. None when it asks for nothing."""
	pressing = threading.Thread(target=dcb.button_controller, args=(phone.call(data, message_id),))
	pressing.start()
	while pressing.is_alive() and not asked.wait(0.005):
		pass
	# What is pressed next asks for itself, instead of waiting for the same answer.
	dcb._listings.clear()
	return pressing if asked.is_set() else None


def test_what_a_slow_host_answers_does_not_cover_another_screen():
	"""With two things pressed one after the other, the first ended over the second: a list, a question waiting for its answer."""
	screens = (("/start", (), "startCommand|schedule"), ("/start", (), "startCommand|mute"), ("/list", (), "startCategory|containers"),
				("/schedule", (), "schedAdd"), ("/settings", (), "settingsLanguage"), ("/settings", (), "settingsAskChannel"),
				("/settings", ("settingsHosts", "settingsHost|h_nas"), "settingsHostRemove|h_nas"), ("/info", (), "startCategory|diagnose"),
				("/info", ("pickHost|Info|h_local",), "pickHosts|Info"), ("/ports", ("portsHost|h_local",), "checkPort|h_local"),
				("/logs", ("pickHost|Logs|h_local", "logs|h_local:05050"), "pickFrom|Logs|h_local:05050"))
	pairs, wrong = 0, []
	with _nothing_outside():
		for command, path, second in screens:
			with _chat(command, (), ("local", "nas"), "") as phone:
				for data in path:
					_press(phone, data, phone.last)
				kinds = {}
				for data in phone.data(phone.last):
					kinds.setdefault(_kind(data), data)
			for first in kinds.values():
				if first in (second, "cerrar"):
					continue
				with _chat(command, (), ("local", "nas"), "") as phone:
					for data in path:
						_press(phone, data, phone.last)
					menu = phone.last
					with _slow(phone.machines["h_local"]) as (asked, go):
						pressing = _pressed_late(phone, first, menu, asked)
						if not pressing or menu not in phone.screen or second not in phone.data(menu):
							continue
						_press(phone, second, menu)
						opened = _screen(phone, menu)
						go.set()
						pressing.join()
					pairs += 1
					if _screen(phone, menu) != opened:
						wrong.append(f"{' > '.join((command, *path))} > {first}, and {second}: {phone.reads(menu)[:60] if menu in phone.screen else 'gone'!r} over {opened[0][:60]!r}")
	assert not wrong, "\n".join(["", *wrong])
	assert pairs > 45, pairs


def test_what_was_done_is_said_even_when_its_screen_has_been_left():
	"""Removing a host leads the list of them with what was removed, and changing its address with how it went: gone the screen, it is said on its own."""
	with _nothing_outside(), _chat("/settings", (), ("local", "nas"), "") as phone:
		for data in ("settingsHosts", "settingsHost|h_nas", "settingsHostRemove|h_nas"):
			_press(phone, data, phone.last)
		menu = phone.last
		with _slow(phone.machines["h_local"]) as (asked, go):
			pressing = _pressed_late(phone, "settingsHostRemoveConfirm|h_nas", menu, asked)
			_press(phone, "settingsHost|h_nas", menu)
			opened = _screen(phone, menu)
			go.set()
			pressing.join()
		assert _screen(phone, menu) == opened and phone.reads() == t.plain(t.text("settings_host_removed", "nas")), phone.sounds()
	probe, status = dcb.host_registry.probe_new_url, dcb.host_registry.host_status
	with _nothing_outside(), _chat("/settings", (), ("local", "nas"), "") as phone:
		dcb.host_registry.probe_new_url = lambda host_id, url: None
		try:
			for data in ("settingsHosts", "settingsHost|h_nas", "settingsHostUrl|h_nas"):
				_press(phone, data, phone.last)
			phone.type("tcp://otra:2375")
			menu, asked, go = phone.last, threading.Event(), threading.Event()
			def late(host_id, *args, **kwargs):
				asked.set()
				go.wait(10)
				return True, None
			dcb.host_registry.host_status = late
			pressing = _pressed_late(phone, "settingsHostUrlConfirm|h_nas", menu, asked)
			dcb.host_registry.host_status = status
			dcb.note_screen(t.ADMIN, menu)
			before = _screen(phone, menu)
			go.set()
			pressing.join()
			assert _screen(phone, menu) == before and "tcp://otra:2375" in phone.reads() and phone.last != menu, phone.sounds()
		finally:
			dcb.host_registry.probe_new_url, dcb.host_registry.host_status = probe, status


def test_the_last_one_pressed_stays_whichever_ends_first():
	"""The one before ended first, and the last was taken for late: Back did nothing."""
	with _nothing_outside(), _chat("/settings", (), ("local", "nas"), "") as phone:
		menu = phone.last
		with _slow(phone.machines["h_local"]) as (asked, go):
			pressing = _pressed_late(phone, "startMenu", menu, asked)
			# Pressed before it, and ending meanwhile.
			dcb._screens[(str(t.ADMIN), menu)] = (next(dcb._screen_numbers), (1, "settings"))
			go.set()
			pressing.join()
		assert phone.reads(menu).startswith("🫡"), phone.reads(menu)


def test_the_same_button_again_does_not_leave_its_screen_twice():
	"""Pressed again because it was taking long, a command of /start was left twice in the chat, and so was the list Back goes to."""
	for command, path, again in (("/start", (), "startCommand|info"), ("/start", (), "startCommand|list"), ("/start", (), "startCommand|stop"),
								("/logs", ("logs|h_local:05050",), "pickFrom|Logs|h_local:05050")):
		with _nothing_outside(), _chat(command, (), ("local",), "") as phone:
			for data in path:
				_press(phone, data, phone.last)
			menu = phone.last
			with _slow(phone.machines["h_local"]) as (asked, go):
				pressing = _pressed_late(phone, again, menu, asked)
				# More than what is taken for a double tap has gone by.
				dcb._left_messages.clear()
				call = phone.call(again, menu)
				dcb.button_controller(call)
				go.set()
				pressing.join()
			assert list(phone.screen) == [menu], (command, again, phone.sounds())


def test_the_one_that_comes_late_does_not_undo_the_one_that_stays():
	"""Two that waited for the same host ended at once, and the second forgot what the list of the first was for: the next one stopped took it away."""
	multiple = store.get("bot.multi_selection")
	store.set("bot.multi_selection", True)
	try:
		with _nothing_outside(), _chat("/start", (), ("local",), "") as phone:
			menu = phone.last
			with _slow(phone.machines["h_local"]) as (asked, go):
				pressing = _pressed_late(phone, "startCommand|info", menu, asked)
				_press(phone, "startCommand|stop", menu)
				# Past the first look, and beaten by a moment.
				moved, dcb.moved_on = dcb.moved_on, lambda *a: False
				go.set()
				pressing.join()
				dcb.moved_on = moved
			assert phone.reads(menu).startswith("⏹️") and phone.reads().startswith("ℹ️") and phone.last != menu, phone.sounds()
			assert dcb.load_multi_action(t.ADMIN, menu), "la lista de detener sigue siéndolo"
			_press(phone, "stop|h_local:01010", menu)
			assert phone.reads(menu).startswith("⏹️"), phone.reads(menu)
	finally:
		store.set("bot.multi_selection", multiple)


def test_a_question_closed_while_the_next_one_is_on_its_way_goes_too():
	"""The containers a task can have take a while to list: closed meanwhile, the question that came was left there, with nothing to answer it."""
	for meanwhile, left in (("schedCancel", 0), ("schedBack", 1)):
		with _nothing_outside(), _chat("/schedule", (), ("local",), "") as phone:
			_press(phone, "schedAdd", phone.last)
			phone.type("Nueva")
			_press(phone, "schedWhen|hour", phone.last)
			question = phone.last
			with _slow(phone.machines["h_local"]) as (asked, go):
				pressing = _pressed_late(phone, "schedAnswer|restart", question, asked)
				# It waits for the one before.
				closing = threading.Thread(target=dcb.button_controller, args=(phone.call(meanwhile, question),))
				closing.start()
				time.sleep(0.05)
				go.set()
				pressing.join()
				closing.join()
			state = t.schedules.load_state(t.ADMIN)
			assert len(phone.screen) == left and bool(state) == bool(left), (meanwhile, phone.sounds())
			assert not left or state["asking"] == "action" and "schedAnswer|restart" in phone.data(), (meanwhile, phone.reads())


@contextlib.contextmanager
def _queue_behind(phone):
	"""With the bot's own queue instead of the phone's, and something in it that is taking its time: gives what lets it go on."""
	waiting, own = dcb.message_queue, dcb.message_queue.add_message
	held, delay = threading.Event(), waiting.delay_between_messages
	waiting.add_message, waiting.delay_between_messages = phone._add, 0
	waiting.queue.put({"func": lambda: held.wait(10), "args": (), "kwargs": {}, "result_queue": None, "idempotent": True})
	try:
		yield held
	finally:
		held.set()
		waiting.drain(5)
		waiting.add_message, waiting.delay_between_messages = own, delay


def test_with_the_queue_behind_a_repaint_does_not_cover_what_was_opened_before_it():
	"""Telegram asking to wait, a log being followed and the task that ended were painted after what had been opened, and over it."""
	follows = dcb.LOGS_FOLLOW_FOR, dcb.LOGS_FOLLOW_EVERY
	with _nothing_outside(), _chat("/logs", (), ("local",), "") as phone:
		machine, lines, menu = phone.machines["h_local"], [], phone.last
		machine.logs = lambda *a, **kw: lines.append(0) or f"línea {len(lines)}".encode()
		dcb.LOGS_FOLLOW_FOR, dcb.LOGS_FOLLOW_EVERY = 20, 0.02
		try:
			phone.press("logs|h_local:05050", menu)
			with _queue_behind(phone) as held:
				going_back = threading.Thread(target=dcb.button_controller, args=(phone.call("pickFrom|Logs|h_local:05050", menu),))
				going_back.start()
				time.sleep(0.2)
				held.set()
				going_back.join()
				dcb.message_queue.drain(5)
				time.sleep(0.1)
				dcb.message_queue.drain(5)
			assert phone.reads(menu).startswith("📜"), phone.reads(menu)
		finally:
			dcb.log_followers.drop(t.ADMIN, menu)
			dcb.LOGS_FOLLOW_FOR, dcb.LOGS_FOLLOW_EVERY = follows
	scheduler = t.schedules.scheduler
	with _nothing_outside(), _chat("/schedule", (), ("local",), "") as phone:
		menu = phone.last
		_press(phone, "schedOpen|501", menu)
		running, go, run_task = threading.Event(), threading.Event(), scheduler.run_task
		scheduler.run_task = lambda *a, **kw: running.set() or go.wait(10)
		try:
			first = threading.Thread(target=dcb.button_controller, args=(phone.call("schedRun|501", menu),))
			first.start()
			running.wait(5)
			with _queue_behind(phone) as held:
				second = threading.Thread(target=dcb.button_controller, args=(phone.call("schedField|501|name", menu),))
				second.start()
				time.sleep(0.1)
				# It ends with the question still waiting its turn.
				go.set()
				first.join()
				held.set()
				second.join()
				dcb.message_queue.drain(5)
			assert "schedCancel" in phone.data(menu), phone.reads(menu)
		finally:
			go.set()
			scheduler.run_task = run_task


def test_what_is_left_and_come_back_to_shows_what_was_done():
	"""While a container stopped, its list or its /info was left and opened again: it went on offering to stop it once stopped."""
	multiple = store.get("bot.multi_selection")
	store.set("bot.multi_selection", True)
	apart = t._projects_apart
	stop = "stop|h_local:01010"
	try:
		for hosts, where, command, path, pressed, away in (
				(("local",), contextlib.nullcontext, "/stop", (), stop, ()),
				(("local",), apart, "/stop", (), stop, ("enterStopProject|", "backToStopLevel1")),
				(("local", "nas"), contextlib.nullcontext, "/stop", ("pickHost|Stop|h_local",), stop, ("pickHosts|Stop", "pickHost|Stop|h_local")),
				(("local",), contextlib.nullcontext, "/info", ("info|h_local:01010",), "act|" + stop, ("infoBack", "info|h_local:01010"))):
			with _nothing_outside(), where(), _chat(command, (), hosts, "") as phone:
				machine, menu, stopping, go = phone.machines["h_local"], phone.last, threading.Event(), threading.Event()
				for data in path:
					_press(phone, data, menu)
				real = machine.stop
				machine.stop = lambda *a, **kw: stopping.set() or go.wait(10) and real(*a, **kw)
				first = threading.Thread(target=dcb.button_controller, args=(phone.call(pressed, menu),))
				first.start()
				stopping.wait(5)
				for data in away:
					_press(phone, next(offered for offered in phone.data(menu) if offered.startswith(data)), menu)
				offered = pressed in phone.data(menu)
				go.set()
				first.join()
				assert offered and pressed not in phone.data(menu), (command, away, offered, phone.reads(menu)[:80])
	finally:
		store.set("bot.multi_selection", multiple)


def test_a_list_left_with_nothing_in_it_does_not_take_away_what_was_opened_since():
	"""The last one stopped, its list was read again to be closed: by then it was a question, which went with it and kept waiting for its answer."""
	multiple = store.get("bot.multi_selection")
	store.set("bot.multi_selection", True)
	leave = ("startCategory|containers", "startCommand|schedule", "schedAdd")
	try:
		for where, up, path, read_again, away in (
				(contextlib.nullcontext, "/web", (), "containers_on", leave),
				(t._projects_apart, "/m-web", ("enterStopProject|",), "project_on", ("backToStopLevel1", *leave))):
			with _nothing_outside(), where(), _chat("/start", (), ("local",), "") as phone:
				for data in phone.machines["h_local"].entries:
					# In the project, one is left; and another out of it, for its list not to be empty.
					data["State"] = "running" if data["Names"] in ([up], ["/web"]) else "exited"
				menu = phone.last
				for data in ("startCommand|stop", *path):
					_press(phone, next(offered for offered in phone.data(menu) if offered.startswith(data)), menu)
				reading, go, read = threading.Event(), threading.Event(), getattr(dcb, read_again)
				def late(*args, **kwargs):
					if threading.current_thread() is stopping and not reading.is_set():
						reading.set()
						go.wait(10)
					return read(*args, **kwargs)
				stopping = threading.Thread(target=dcb.button_controller, args=(
					phone.call(next(offered for offered in phone.data(menu) if offered.startswith("stop|")), menu),))
				setattr(dcb, read_again, late)
				try:
					stopping.start()
					assert reading.wait(5), (up, phone.reads(menu))
					for data in away:
						_press(phone, data, menu)
					question = _screen(phone, menu)
					go.set()
					stopping.join()
				finally:
					go.set()
					setattr(dcb, read_again, read)
				assert _screen(phone, menu) == question and "schedCancel" in phone.data(menu), (up, phone.sounds())
	finally:
		store.set("bot.multi_selection", multiple)


def test_a_screen_that_changes_by_itself_is_still_the_one_pressed():
	"""A log being followed is painted every five seconds: painted while Back waits for the host, it is not another screen, and Back works."""
	with _nothing_outside(), _chat("/logs", (), ("local",), "") as phone:
		_press(phone, next(data for data in phone.data() if data.startswith("logs|")), phone.last)
		menu = phone.last
		with _slow(phone.machines["h_local"]) as (asked, go):
			pressing = _pressed_late(phone, next(data for data in phone.data() if data.startswith("pickFrom|")), menu, asked)
			dcb.edit_message_text_sync("<b>Logs</b>\notra línea", t.ADMIN, menu, reply_markup=t._keyboard([("Cerrar", "cerrar")]))
			go.set()
			pressing.join()
		assert phone.reads(menu).startswith("📜") and len(phone.screen) == 1, phone.sounds()


def test_what_is_typed_is_answered_in_one_message():
	"""Refused, a setting was answered with two: why, and the whole screen again under it."""
	typed = (
		("/settings", ("settingsUpdates", "settingsUpdateTimeType"), ("xx", "8:30")),
		("/settings", ("settingsUpdates", "settingsAskInterval"), ("xx", "5")),
		("/settings", ("settingsAskChannel",), ("xx",)),
		("/settings", ("settingsHosts", "settingsHostAdd"), ("xx",)),
		("/settings", ("settingsHosts", "settingsHost|h_nas", "settingsHostRename|h_nas"), ("casita",)),
		("/settings", ("settingsHosts", "settingsHost|h_nas", "settingsHostUrl|h_nas"), ("xx", "ftp://nas")),
		("/schedule", ("schedAdd",), ("copia", "Otra")),
		("/schedule", ("schedOpen|501", "schedField|501|cron"), ("xx", "8:30")),
		("/mute", (), ("xx", "30")),
		("/ports", ("portsHost|h_local", "checkPort|h_local"), ("xx", "8080")),
	)
	for command, buttons_pressed, answers in typed:
		for answer in answers:
			with _chat(command, (), ("local", "nas"), "") as phone:
				for data in buttons_pressed:
					_press(phone, data, phone.last)
				asked = phone.last
				if answer == "xx" and "settingsAskChannel" in buttons_pressed:
					dcb.bot.send_message = _refuses(Exception("chat not found"))
				phone.type(answer)
				where = (command, *buttons_pressed, answer)
				assert asked not in phone.screen and len(phone.screen) == 1, (where, phone.sounds())
				# Muted, there is nothing left to do from it.
				assert t.text("button_close") in phone.labels() or dcb.is_muted(), (where, phone.reads())


def test_a_host_that_does_not_answer_does_not_throw_a_task_away():
	"""Asked for its container with the host down for a moment, all that had been answered was lost, and it said there were none."""
	with _chat("/schedule", (), ("local",), "") as phone:
		status = dcb.host_registry.status_snapshot
		_press(phone, "schedAdd", phone.last)
		phone.type("Nueva")
		_press(phone, "schedWhen|hour", phone.last)
		dcb.host_registry.status_snapshot = lambda *a, **kw: {"h_local": (False, "no route to host")}
		try:
			_press(phone, "schedAnswer|restart", phone.last)
		finally:
			dcb.host_registry.status_snapshot = status
		assert t.plain(t.text("starting_host_silent")) in phone.reads() and "Nueva" in phone.reads() and "schedAnswer|restart" in phone.data(), phone.reads()
		_press(phone, "schedAnswer|restart", phone.last)
		assert "schedAnswer|0" in phone.data(), phone.reads()


def test_checking_everything_names_the_host_that_was_not():
	"""The list of what there is to update read as everyone's, with one of them down."""
	with _nothing_outside(), _chat("/checkupdate", (), ("local", "nas"), "") as phone:
		status = dcb.host_registry.status_snapshot
		dcb.host_registry.status_snapshot = lambda *a, **kw: {"h_local": (True, None), "h_nas": (False, "no route to host")}
		try:
			_press(phone, "pickAll|CheckUpdate", phone.last)
		finally:
			dcb.host_registry.status_snapshot = status
		assert t.plain(t.text("error_checking_project_updates", "🖥️ nas")) in phone.reads(), phone.sounds()


def test_every_button_paints_its_message_and_goes_back():
	with _nothing_outside():
		wrong, pressed = _all_pressed()
	assert not wrong, "\n".join(["", *wrong])
	# That it does get everywhere, and does not go quiet some day.
	assert len(pressed) >= 85, (len(pressed), sorted(pressed))


def test_so_does_every_button_with_two_hosts_a_channel_and_projects_apart():
	with _nothing_outside(), t._projects_apart():
		wrong, pressed = _all_pressed(hosts=("local", "nas"), channel="-100123")
	assert not wrong, "\n".join(["", *wrong])
	assert {"pickHosts", "settingsHostPause", "settingsHostTest", "enterLogsProject", "settingsClearChannel"} <= pressed, sorted(pressed)
