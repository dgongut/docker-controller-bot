"""
Other machines: the list, the magic packet, the status probe and the ssh
command that powers them off.
"""

import errno
import os
import shutil
import socket
import subprocess
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

import machines
import store

MAC = "30:56:0F:70:E1:F3"


def setup(machines_list=None):
	_, root = harness.temp_storage()
	store.set("machines", machines_list if machines_list is not None else [])
	return root


def test_an_added_machine_gets_defaults_mac_normalised_and_its_own_id():
	root = setup()
	entry = machines.add_machine("PC Samuel", "30-56-0f-70-e1-f3", address="192.168.2.82", ssh="Samuel@192.168.2.82")
	assert entry["id"].startswith("m_") and len(entry["id"]) == 6, entry
	assert entry["name"] == "PC Samuel"
	assert entry["mac"] == MAC
	assert entry["address"] == "192.168.2.82"
	assert entry["broadcast"] == "255.255.255.255"
	assert entry["port"] == 9
	assert entry["probe_port"] == 22
	assert entry["ssh"] == "Samuel@192.168.2.82"
	assert entry["shutdown"] == "poweroff"
	assert entry["reboot"] == "reboot"
	assert machines.machine(entry["id"]) == entry
	assert machines.machines() == [entry]


def test_a_repeated_or_broken_mac_is_refused_with_a_reason():
	root = setup()
	machines.add_machine("PC", MAC)
	for mac, reason in (("", "no_mac"), ("no-es-mac", "bad_mac"), (MAC, "duplicate")):
		try:
			machines.add_machine("Otro", mac)
		except machines.MachineRejected as e:
			assert e.reason == reason, (mac, e.reason)
		else:
			raise AssertionError(f"se aceptó {mac!r}")
	assert len(machines.machines()) == 1


def test_renaming_updating_and_removing_a_machine():
	root = setup()
	entry = machines.add_machine("PC", MAC)
	machine_id = entry["id"]
	assert machines.rename_machine(machine_id, "  PC Samuel  ") is True
	assert machines.machine(machine_id)["name"] == "PC Samuel"
	assert machines.rename_machine(machine_id, "   ") is False
	assert machines.rename_machine("m_nope", "x") is False

	assert machines.update_machine(machine_id, "shutdown", "shutdown /s /t 0") is True
	assert machines.update_machine(machine_id, "reboot", "shutdown /r /t 0") is True
	assert machines.machine(machine_id)["shutdown"] == "shutdown /s /t 0"
	assert machines.update_machine(machine_id, "port", 7) is False
	try:
		machines.update_machine(machine_id, "shutdown", "   ")
	except machines.MachineRejected as e:
		assert e.reason == "invalid"
	else:
		raise AssertionError("se aceptó un comando vacío")

	assert machines.remove_machine("m_nope") is False
	assert machines.remove_machine(machine_id) is True
	assert machines.machines() == []


def test_the_magic_packet_is_the_broadcast_bytes_and_the_mac_sixteen_times():
	packet = machines.magic_packet(MAC)
	assert len(packet) == 102
	assert packet[:6] == b"\xff" * 6
	assert packet[6:] == bytes.fromhex("30560F70E1F3") * 16
	try:
		machines.magic_packet("nope")
	except ValueError:
		pass
	else:
		raise AssertionError("se aceptó una MAC inválida")


def test_reading_what_someone_typed():
	assert machines.parse_definition(f"PC Samuel {MAC} 192.168.2.82 Samuel@192.168.2.82") == (
		"PC Samuel", MAC, "192.168.2.82", "Samuel@192.168.2.82")
	assert machines.parse_definition("30-56-0f-70-e1-f3") == ("equipo", MAC, None, None)
	assert machines.parse_definition(f"{MAC} 192.168.2.82") == ("192.168.2.82", MAC, "192.168.2.82", None)
	assert machines.parse_definition(f"{MAC} Samuel@192.168.2.82") == (
		"equipo", MAC, None, "Samuel@192.168.2.82")
	assert machines.parse_definition("nas.local Samuel@nas.local " + MAC) == (
		"nas.local", MAC, "nas.local", "Samuel@nas.local")
	assert machines.parse_definition("PC de casa 30:56:0F:70:E1:F3") == ("PC de casa", MAC, None, None)
	assert machines.parse_definition("sin mac ninguna") == ("sin mac ninguna", None, None, None)


class FakeSocket:
	"""Stands in for a socket, remembering what was asked of it."""

	def __init__(self, fail_on=None):
		self.sent = []
		self.options = []
		self.timeouts = []
		self.closed = False
		self.fail_on = fail_on

	def setsockopt(self, *args):
		self.options.append(args)

	def settimeout(self, value):
		self.timeouts.append(value)

	def sendto(self, data, target):
		if self.fail_on is not None and len(self.sent) >= self.fail_on:
			raise OSError("network down")
		self.sent.append((data, target))

	def connect(self, target):
		if isinstance(self.fail_on, Exception):
			raise self.fail_on

	def close(self):
		self.closed = True


def test_waking_sends_three_packets_to_the_broadcast_and_three_to_the_address():
	root = setup()
	entry = machines.add_machine("PC", MAC, address="192.168.2.82")
	fake = FakeSocket()
	original = socket.socket
	socket.socket = lambda *a, **kw: fake
	try:
		ok, reason = machines.wake(entry["id"])
	finally:
		socket.socket = original
	assert (ok, reason) == (True, "sent")
	assert len(fake.sent) == 6, fake.sent
	assert [target for _, target in fake.sent] == [("255.255.255.255", 9)] * 3 + [("192.168.2.82", 9)] * 3
	assert all(data == machines.magic_packet(MAC) for data, _ in fake.sent)
	assert fake.options == [(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)]
	assert fake.closed


def test_waking_without_an_address_only_uses_the_broadcast_and_failures_do_not_raise():
	root = setup()
	entry = machines.add_machine("PC", MAC)
	fake = FakeSocket()
	original = socket.socket
	socket.socket = lambda *a, **kw: fake
	try:
		ok, _ = machines.wake(entry["id"])
	finally:
		socket.socket = original
	assert ok and [target for _, target in fake.sent] == [("255.255.255.255", 9)] * 3

	broken = FakeSocket(fail_on=1)
	socket.socket = lambda *a, **kw: broken
	try:
		ok, reason = machines.wake(entry["id"])
	finally:
		socket.socket = original
	assert ok is False and reason
	assert machines.wake("m_nope") == (False, "missing")


def test_status_reads_a_refused_connection_as_a_machine_that_is_on():
	root = setup()
	entry = machines.add_machine("PC", MAC, address="192.168.2.82")
	original = socket.socket

	for error, expected in ((None, "on"), (OSError(errno.ECONNREFUSED, "refused"), "on"),
			(OSError(errno.EHOSTUNREACH, "unreachable"), "off"), (socket.timeout("timed out"), "off")):
		fake = FakeSocket(fail_on=error)
		socket.socket = lambda *a, **kw: fake
		try:
			assert machines.status(entry["id"]) == expected, (error, expected)
		finally:
			socket.socket = original
		assert fake.timeouts == [machines.STATUS_TIMEOUT_SECONDS]
		assert fake.closed

	plain = machines.add_machine("Sin dirección", "AA:BB:CC:DD:EE:FF")
	assert machines.status(plain["id"]) == "unknown"
	assert machines.status("m_nope") == "unknown"


def test_power_needs_ssh_and_runs_the_configured_command_as_one_line():
	root = setup()
	entry = machines.add_machine("PC", MAC)
	assert machines.power(entry["id"]) == (False, "no_ssh")

	assert machines.update_machine(entry["id"], "ssh", "Samuel@192.168.2.82") is True
	assert machines.update_machine(entry["id"], "shutdown", "shutdown /s /t 0") is True
	seen = []

	def run(argv, **kwargs):
		seen.append((argv, kwargs))
		result = MagicMock()
		result.returncode = 0
		result.stdout = result.stderr = ""
		return result

	original = subprocess.run
	subprocess.run = run
	try:
		assert machines.power(entry["id"]) == (True, "ok")
		assert machines.power(entry["id"], reboot=True) == (True, "ok")
	finally:
		subprocess.run = original
	assert seen[0][0] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
		"Samuel@192.168.2.82", "shutdown /s /t 0"], seen[0][0]
	assert seen[1][0][-1] == "reboot"
	assert seen[0][1]["timeout"] == machines.SSH_TIMEOUT_SECONDS

	for code, stderr, expected in ((255, "Connection refused", "ssh"),
			(1, "Permission denied", "Permission denied"), (1, "", "exit 1")):
		def failing(argv, **kwargs):
			result = MagicMock()
			result.returncode = code
			result.stdout = ""
			result.stderr = stderr
			return result

		subprocess.run = failing
		try:
			assert machines.power(entry["id"]) == (False, expected), (code, stderr)
		finally:
			subprocess.run = original


def test_z_the_machine_screens_offer_buttons_that_fit_and_are_registered():
	root = setup()
	dcb, _, _ = harness.load_bot(env={"LANGUAGE": "ES", "BUTTON_COLUMNS": "3"})
	import callback_registry

	previous = store.get("machines")
	store.set("machines", [{
		"id": "m_local", "name": "PC Samuel", "mac": MAC, "address": "127.0.0.1",
		"broadcast": "255.255.255.255", "port": 9, "probe_port": 1,
		"ssh": "Samuel@127.0.0.1", "shutdown": "poweroff", "reboot": "reboot",
	}])
	try:
		text, markup = dcb.build_settings_machines()
		assert any("PC Samuel" in label for label in harness.keyboard_labels(markup))
		assert "m_local" in harness.keyboard_callbacks(markup)[0]
		text, markup = dcb.build_settings_machine("m_local")
		assert MAC in text and "Samuel@127.0.0.1" in text
		keyboards = [dcb.build_settings_machines()[1], markup,
			dcb.build_settings_machine_shutdown("m_local")[1],
			dcb.build_settings_machine_reboot("m_local")[1],
			dcb.build_settings_machine_remove("m_local")[1]]
		callbacks = [data for keyboard in keyboards for data in harness.keyboard_callbacks(keyboard)]
		assert "settingsMachines" in harness.keyboard_callbacks(dcb.build_settings()[1])
		for data in callbacks:
			assert len(data.encode()) <= 64, data
			assert callback_registry.parse(data)[0].name
		assert any(data.startswith("settingsMachineWake|m_local") for data in callbacks)
		assert any(data.startswith("settingsMachineShutdownConfirm|m_local") for data in callbacks)
	finally:
		store.set("machines", previous)
