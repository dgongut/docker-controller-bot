"""
Other machines on the network: wake them, shut them down, reboot them, and
tell whether they are up.

Wake-on-LAN and the status probe need nothing installed on the machine: one
is a magic packet over UDP, the other a TCP connection to its port. Powering
a machine off reuses the ssh client the image already carries for ssh://
hosts. The list lives in the store, so /settings and /machines share it.
"""

import errno
import re
import shlex
import socket
import subprocess
import uuid

import store

MAC_PATTERN = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")
IPV4_PATTERN = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
HOSTNAME_PATTERN = re.compile(
	r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$")

# What a new machine starts with. Address and ssh are optional: without an
# address its state cannot be probed, and without ssh it cannot be powered.
MACHINE_DEFAULTS = {
	"address": "",
	"broadcast": "255.255.255.255",
	"port": 9,
	"probe_port": 22,
	"ssh": "",
	"shutdown": "poweroff",
	"reboot": "reboot",
}

# How long the status probe waits before calling a machine off.
STATUS_TIMEOUT_SECONDS = 1.5
# How long the ssh command gets before it is given up.
SSH_TIMEOUT_SECONDS = 30


class MachineRejected(Exception):
	"""A machine that will not be added or changed, with why as its reason."""

	def __init__(self, reason):
		super().__init__(reason)
		self.reason = reason


def normalize_mac(mac):
	"""A MAC as AA:BB:CC:DD:EE:FF, from either colon or dash notation, or None."""
	text = (mac or "").strip()
	if not MAC_PATTERN.match(text):
		return None
	return ":".join(text.replace("-", ":").split(":")).upper()


def _looks_like_address(token):
	"""Whether a token looks like an IPv4 or a hostname, to take as the address."""
	match = IPV4_PATTERN.match(token)
	if match:
		return all(0 <= int(part) <= 255 for part in match.groups())
	return bool(HOSTNAME_PATTERN.match(token))


def _new_id(current):
	"""A machine id nobody in the list is using, as m_xxxx."""
	used = {entry.get("id") for entry in current}
	while True:
		candidate = f"m_{uuid.uuid4().hex[:4]}"
		if candidate not in used:
			return candidate


def machines():
	"""Every configured machine, as a copy: what a caller does to it is its own."""
	return list(store.get("machines") or [])


def machine(machine_id):
	"""One machine by id, or None."""
	return next((entry for entry in machines() if entry.get("id") == machine_id), None)


def add_machine(name, mac, address=None, ssh=None):
	"""
	Adds a machine and returns its entry.

	Only the MAC is required: it is what wake needs. Raises MachineRejected
	with "no_mac" or "bad_mac" for a missing or unreadable one, and with
	"duplicate" when another entry already has that MAC.
	"""
	raw_mac = (mac or "").strip()
	if not raw_mac:
		raise MachineRejected("no_mac")
	normalized = normalize_mac(raw_mac)
	if normalized is None:
		raise MachineRejected("bad_mac")
	current = machines()
	if any(entry.get("mac") == normalized for entry in current):
		raise MachineRejected("duplicate")
	address = (address or "").strip()
	entry = {
		"id": _new_id(current),
		"name": (name or "").strip() or address or "equipo",
		"mac": normalized,
		**MACHINE_DEFAULTS,
		"address": address,
		"ssh": (ssh or "").strip(),
	}
	current.append(entry)
	store.set("machines", current)
	return entry


def remove_machine(machine_id):
	"""Drops a machine. Whether there was one to drop."""
	current = machines()
	kept = [entry for entry in current if entry.get("id") != machine_id]
	if len(kept) == len(current):
		return False
	store.set("machines", kept)
	return True


def rename_machine(machine_id, name):
	"""Renames a machine. Whether the name was usable and there was one to rename."""
	name = (name or "").strip()
	if not name:
		return False
	current = machines()
	entry = next((item for item in current if item.get("id") == machine_id), None)
	if entry is None:
		return False
	entry["name"] = name
	store.set("machines", current)
	return True


def update_machine(machine_id, field, value):
	"""
	Changes address, ssh, shutdown or reboot. Whether it was changed.

	The commands may not be blank: a machine with an empty shutdown command
	would be one the button cannot use, and the screen would not say why.
	"""
	if field not in ("address", "ssh", "shutdown", "reboot"):
		return False
	text = (value or "").strip()
	if field in ("shutdown", "reboot"):
		try:
			parts = shlex.split(text)
		except ValueError:
			parts = []
		if not parts:
			raise MachineRejected("invalid")
	current = machines()
	entry = next((item for item in current if item.get("id") == machine_id), None)
	if entry is None:
		return False
	entry[field] = text
	store.set("machines", current)
	return True


def parse_definition(raw):
	"""
	Reads "name MAC [address] [user@ssh]" into (name, mac, address, ssh).

	Every part but the MAC is optional and in any order: a token that is a MAC
	is the MAC, one with @ is the ssh destination, one that looks like an IP
	or hostname is the address, and whatever is left (spaces included) is the
	name. Without a name, the address serves as one, or "equipo".
	"""
	mac = address = ssh = None
	name_parts = []
	for token in (raw or "").split():
		if mac is None and MAC_PATTERN.match(token):
			mac = normalize_mac(token)
		elif ssh is None and "@" in token:
			ssh = token
		elif address is None and _looks_like_address(token):
			address = token
		else:
			name_parts.append(token)
	name = " ".join(name_parts).strip() or address or "equipo"
	return name, mac, address, ssh


def magic_packet(mac):
	"""The 102-byte Wake-on-LAN packet: six 0xFF bytes and the MAC sixteen times."""
	normalized = normalize_mac(mac)
	if normalized is None:
		raise ValueError(f"Invalid MAC address: {mac!r}")
	return b"\xff" * 6 + bytes.fromhex(normalized.replace(":", "")) * 16


def wake(machine_id):
	"""
	Sends the magic packet three times to the broadcast address and, when the
	machine has one, to its own address too: some networks drop broadcasts.

	Never raises: returns (ok, reason), with "missing" for an unknown machine.
	"""
	entry = machine(machine_id)
	if entry is None:
		return False, "missing"
	normalized = normalize_mac(entry.get("mac"))
	if normalized is None:
		return False, "bad_mac"
	packet = magic_packet(normalized)
	try:
		port = int(entry.get("port") or 9)
	except (TypeError, ValueError):
		port = 9
	targets = [(entry.get("broadcast") or "255.255.255.255", port)]
	address = (entry.get("address") or "").strip()
	if address:
		targets.append((address, port))
	try:
		sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
	except OSError as e:
		return False, str(e)
	try:
		sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
		for target in targets:
			for _ in range(3):
				sender.sendto(packet, target)
	except OSError as e:
		return False, str(e)
	finally:
		sender.close()
	return True, "sent"


def status(machine_id):
	"""
	Whether a machine is up: "on", "off" or "unknown".

	A TCP probe to address:probe_port. An accepted connection and a refused
	one both mean the machine is there — refused is what a firewall or a shut
	sshd answers. A timeout or any other error means it does not answer; with
	no address there is nothing to probe.
	"""
	entry = machine(machine_id)
	if entry is None:
		return "unknown"
	address = (entry.get("address") or "").strip()
	if not address:
		return "unknown"
	try:
		port = int(entry.get("probe_port") or 22)
	except (TypeError, ValueError):
		port = 22
	probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
	probe.settimeout(STATUS_TIMEOUT_SECONDS)
	try:
		probe.connect((address, port))
	except OSError as e:
		if e.errno == errno.ECONNREFUSED:
			return "on"
		return "off"
	finally:
		probe.close()
	return "on"


def power(machine_id, reboot=False):
	"""
	Runs the machine's shutdown or reboot command over ssh.

	Returns (ok, message). "ok" on success; "no_ssh" when the machine has no
	ssh destination; "ssh" when ssh itself could not connect (its exit code
	255); "timeout" when it took too long; and otherwise what the command
	printed on its error output.

	The command goes as one argument, as typed: ssh joins its arguments and
	hands the line to the remote shell, so "shutdown /s /t 0" works on a
	Windows OpenSSH as well as "poweroff" does on a Linux one.
	"""
	entry = machine(machine_id)
	if entry is None:
		return False, "missing"
	target = (entry.get("ssh") or "").strip()
	if not target:
		return False, "no_ssh"
	command = (entry.get("reboot" if reboot else "shutdown") or "").strip()
	try:
		parts = shlex.split(command)
	except ValueError:
		parts = []
	if not parts:
		return False, "no_command"
	argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", target, command]
	try:
		result = subprocess.run(argv, capture_output=True, text=True, timeout=SSH_TIMEOUT_SECONDS)
	except subprocess.TimeoutExpired:
		return False, "timeout"
	except OSError as e:
		return False, str(e)
	if result.returncode == 0:
		return True, "ok"
	detail = (result.stderr or result.stdout or "").strip()
	if result.returncode == 255:
		return False, "ssh"
	return False, detail or f"exit {result.returncode}"
