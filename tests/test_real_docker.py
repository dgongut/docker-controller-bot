"""
The update, against a real Docker daemon.

Everything else in this directory runs against doubles, which can say whether
the rollback deletes the right container but not whether the container that
comes back is the one that went in. Only Docker can say that: whether it
accepts the configuration the bot hands it, and whether what it builds from
it matches what was there. So these create containers with as much
configuration as a docker-compose can carry, update them with the bot's own
code, and compare `docker inspect` before and after.

Every one of these found something the doubles could not: anonymous volumes
— an image's VOLUME nobody mapped, a database's data directory — came back
empty; read-only mounts came back writable; `stop_grace_period`, `-P` and
`expose:` were dropped; a container never started was started; a `--rm`
container was lost; and whatever shared a namespace with an updated
container outside Compose was left inside the dead one.

	python3 tests/run_all.py --docker

Needs a daemon on /var/run/docker.sock, and pulls `registry:2` and
`alpine:3.25.1` the first time. Updates need a registry to pull the "new"
image from, so one runs on 127.0.0.1:55000 for the duration.

Only what these tests create is touched: every container, network and volume
is called `dcbtest-…` and labelled `dcbtest=1`, and the clean-up deletes only
what has both.
"""

import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

if harness.SRC not in sys.path:
	sys.path.insert(0, harness.SRC)

import docker
import docker.errors
import docker.types

import docker_update

PREFIX = "dcbtest-"
LABEL = {"dcbtest": "1"}
REGISTRY_NAME = f"{PREFIX}registry"
REGISTRY = "localhost:55000"
IMAGE = f"{REGISTRY}/dcbtest/app"
BASE = "alpine:3.25.1"

# PID 1 ignores SIGTERM unless it says otherwise, and every stop would then
# wait out its whole grace period: minutes, across the file.
KEEP_ALIVE = '["sh", "-c", "trap \'exit 0\' TERM; sleep 3600 & wait"]'

client = docker.from_env()


# --- Fixtures ----------------------------------------------------------------

def _ensure_registry():
	try:
		registry = client.containers.get(REGISTRY_NAME)
		if registry.status != "running":
			registry.start()
	except docker.errors.NotFound:
		client.containers.run("registry:2", name=REGISTRY_NAME, detach=True, labels=LABEL,
								ports={"5000/tcp": ("127.0.0.1", 55000)})
	deadline = time.time() + 30
	while time.time() < deadline:
		try:
			import requests
			if requests.get(f"http://{REGISTRY}/v2/", timeout=2).ok:
				return
		except Exception:
			pass
		time.sleep(0.5)
	raise AssertionError("el registro local no arrancó")


def publish(version, extra="", tag="latest", cmd=KEEP_ALIVE, image=IMAGE):
	"""
	Builds and pushes a version of the test image, and returns its id.

	Pushing the same tag again is what an upstream release looks like from
	the host: the container still runs the old id, and a pull brings the new.
	"""
	dockerfile = (f"FROM {BASE}\n"
					f'LABEL app.version="{version}"\n'
					f"ENV APP_VERSION={version}\n"
					f"{extra}\n"
					f"CMD {cmd}\n")
	reference = f"{image}:{tag}"
	image, _ = client.images.build(fileobj=io.BytesIO(dockerfile.encode()), tag=reference, rm=True, labels=LABEL)
	for line in client.images.push(reference, stream=True, decode=True):
		if "error" in line:
			raise AssertionError(f"push falló: {line}")
	return image.id


# The tests that play the bot itself need a container by its name. Taken for
# ours only with the label as well: a real bot called the same never has it.
BOT_STAND_IN = harness.BOOTSTRAP_ENV["CONTAINER_NAME"]


def _ours(resource):
	labels = (resource.attrs.get("Labels") or (resource.attrs.get("Config") or {}).get("Labels") or {})
	return ((resource.name.startswith(PREFIX) or resource.name == BOT_STAND_IN)
			and labels.get("dcbtest") == "1")


def cleanup():
	"""Removes what these tests made, and only that."""
	subprocess.run(["docker", "compose", "-p", "dcbtest", "down", "-v", "--remove-orphans"],
					capture_output=True)
	for container in client.containers.list(all=True, filters={"label": "dcbtest=1"}):
		if container.name != REGISTRY_NAME and _ours(container):
			container.remove(force=True, v=True)
	for network in client.networks.list(filters={"label": "dcbtest=1"}):
		if _ours(network):
			network.remove()
	for volume in client.volumes.list(filters={"label": "dcbtest=1"}):
		if _ours(volume):
			volume.remove(force=True)
	client.volumes.prune(filters={"label": "dcbtest=1"})


def run(name, **kwargs):
	kwargs.setdefault("labels", {}).update(LABEL)
	return client.containers.run(f"{IMAGE}:latest", name=PREFIX + name, detach=True, **kwargs)


def update(container, tag=None):
	"""docker_update's update, exactly as DockerManager.update calls it."""
	container.reload()
	config = docker_update.extract_container_config(container, tag)
	errors = []
	result = docker_update.perform_update(
		client=client, container=container, config=config, container_name=container.name,
		message=None, edit_message_func=lambda *a, **k: None, debug_func=lambda m: None,
		error_func=errors.append, get_text_func=lambda key, *a: key,
		save_status_func=lambda *a: None, container_id_length=12, telegram_group=0)
	return result, errors


def fetch(name):
	return client.containers.get(PREFIX + name)


def _setup():
	_ensure_registry()
	cleanup()


# --- Comparing what came back --------------------------------------------------

def _flat(value, prefix=""):
	"""
	Every leaf by its dotted path. Empty is empty — Docker reports `[]`, `{}`
	and null for the same nothing depending on how a field was set — and a
	list of strings is a set: link order means nothing.
	"""
	out = {}
	if isinstance(value, dict) and value:
		for key, inner in value.items():
			out.update(_flat(inner, f"{prefix}.{key}" if prefix else key))
	elif value in ([], {}, ""):
		out[prefix] = None
	elif isinstance(value, list) and all(isinstance(item, str) for item in value):
		out[prefix] = sorted(value)
	else:
		out[prefix] = value
	return out


# What is the container's own and changes by being a new one, or what the new
# image is supposed to change.
VOLATILE = ("Id", "Created", "State", "Image", "ImageManifestDescriptor", "ResolvConfPath",
			"HostnamePath", "HostsPath", "LogPath", "RestartCount", "GraphDriver", "Mounts",
			"NetworkSettings.SandboxID", "NetworkSettings.SandboxKey", "NetworkSettings.Ports",
			"Config.Image", "Config.Env", "Config.Labels.app.version",
			# docker-py lists every bind's target as a volume too; harmless.
			"Config.Volumes")
VOLATILE_PARTS = ("EndpointID", "NetworkID", "DNSNames", ".Gateway", ".IPAddress", ".IPPrefixLen",
					".GlobalIPv6", ".IPv6Gateway")


def _without_own_alias(attrs):
	"""
	The inspect without the alias API 1.44 (Docker 25) adds with the
	container's own short id: a new container has another one.
	"""
	import copy
	attrs = copy.deepcopy(attrs)
	own = (attrs.get("Id") or "")[:12]
	for endpoint in ((attrs.get("NetworkSettings") or {}).get("Networks") or {}).values():
		if isinstance(endpoint, dict) and endpoint.get("Aliases"):
			endpoint["Aliases"] = [alias for alias in endpoint["Aliases"] if alias != own]
	return attrs


def differences(before, after, allowed=()):
	fa, fb = _flat(_without_own_alias(before)), _flat(_without_own_alias(after))
	found = {}
	for key in sorted(set(fa) | set(fb)):
		if any(key == v or key.startswith(v + ".") for v in VOLATILE + tuple(allowed)):
			continue
		if any(part in key for part in VOLATILE_PARTS):
			continue
		if fa.get(key) != fb.get(key):
			found[key] = (fa.get(key), fb.get(key))
	return found


def carried_anonymous_mounts(before, after):
	"""
	`after` with the Source the update gave each anonymous `--mount
	type=volume` taken out again, once checked: it has to be the volume the
	old container had there, by name, which is how the data survives
	(docker_update's `mount_volume_names`, as compose does on a recreate).
	"""
	import copy
	old_names = {m.get("Destination"): m.get("Name") for m in before.get("Mounts") or [] if m.get("Type") == "volume"}
	sourceless = {m.get("Target") for m in (before.get("HostConfig") or {}).get("Mounts") or []
					if m.get("Type") == "volume" and not m.get("Source")}
	after = copy.deepcopy(after)
	for mount in (after.get("HostConfig") or {}).get("Mounts") or []:
		# Required, not just accepted: without it the new container got a fresh,
		# empty volume, and the Mounts would read the same as before.
		if mount.get("Target") in sourceless and old_names.get(mount.get("Target")):
			assert mount.get("Source") == old_names[mount["Target"]], (mount, old_names)
			del mount["Source"]
	return after


# --- Tests -------------------------------------------------------------------

def _full_container():
	"""
	As much configuration as one container takes, running on version 1.

	Shared by the update test and the /compose round trip: both have to give
	back every bit of it.
	"""
	publish("1")
	net1 = client.networks.create(f"{PREFIX}net1", labels=LABEL, ipam=docker.types.IPAMConfig(
		pool_configs=[docker.types.IPAMPool(subnet="172.31.250.0/24")]))
	net2 = client.networks.create(f"{PREFIX}net2", labels=LABEL, ipam=docker.types.IPAMConfig(
		pool_configs=[docker.types.IPAMPool(subnet="172.31.251.0/24")]))
	client.volumes.create(f"{PREFIX}vol", labels=LABEL)
	api = client.api
	host_config = api.create_host_config(
		binds=[f"{PREFIX}vol:/data:rw"],
		port_bindings={80: ("127.0.0.1", 55001), "53/udp": 55002},
		publish_all_ports=True,
		restart_policy={"Name": "on-failure", "MaximumRetryCount": 3},
		cap_add=["NET_ADMIN"], cap_drop=["MKNOD"], security_opt=["no-new-privileges:true"],
		mem_limit="64m", mem_reservation="32m", nano_cpus=500000000, cpu_shares=512, pids_limit=100,
		ulimits=[docker.types.Ulimit(name="nofile", soft=1024, hard=2048)],
		sysctls={"net.ipv4.tcp_keepalive_time": "600"}, shm_size="32m", init=True,
		log_config=docker.types.LogConfig(type="json-file", config={"max-size": "1m", "max-file": "2"}),
		devices=["/dev/zero:/dev/myzero:rwm"], group_add=["audio"], oom_score_adj=100,
		tmpfs={"/scratch": "size=1m"}, dns=["1.1.1.1"], dns_search=["example.org"], dns_opt=["ndots:2"],
		extra_hosts={"foo": "10.0.0.1"}, network_mode=f"{PREFIX}net1",
		mounts=[docker.types.Mount(target="/ro", source=f"{PREFIX}vol", type="volume", read_only=True)],
	)
	networking = api.create_networking_config({f"{PREFIX}net1": api.create_endpoint_config(
		ipv4_address="172.31.250.10", aliases=["web"], mac_address="02:42:ac:1f:fa:0a",
		link_local_ips=["169.254.7.7"])})
	created = api.create_container(
		f"{IMAGE}:latest", name=f"{PREFIX}full", command=["sh", "-c", "trap 'exit 0' TERM; sleep 999 & wait"],
		environment=["FOO=bar"], labels={**LABEL, "user.label": "x"}, working_dir="/tmp", user="1000:1000",
		hostname="fullhost", domainname="example.org", stop_signal="SIGINT", stop_timeout=42,
		healthcheck={"test": ["CMD", "true"], "interval": 5_000_000_000},
		volumes=["/anon"], ports=[80, (53, "udp"), 8080, 9090],
		host_config=host_config, networking_config=networking)
	container = client.containers.get(created["Id"])
	net2.connect(container, aliases=["second"], ipv4_address="172.31.251.20", link_local_ips=["169.254.8.8"])
	container.start()
	container.exec_run(["sh", "-c", "echo keep > /anon/file"], user="root")
	container.reload()
	return container


def test_a_container_with_everything_comes_back_identical():
	"""
	As much configuration as one container takes, and every bit of it has to
	survive. Anything in the diff is something a user would find missing.
	"""
	_setup()
	try:
		container = _full_container()
		before = container.attrs

		publish("2")
		result, errors = update(container)
		assert result == "updated_container", (result, errors)

		after = fetch("full")
		assert after.status == "running", after.status
		# What the new image is meant to change, it changed.
		assert "APP_VERSION=2" in after.attrs["Config"]["Env"] and "FOO=bar" in after.attrs["Config"]["Env"]
		assert after.attrs["Config"]["Labels"]["app.version"] == "2"
		# The anonymous volume is the same volume, under its name now.
		assert after.exec_run(["cat", "/anon/file"]).output == b"keep\n"
		found = differences(before, after.attrs, allowed=(
			# The anonymous volume, carried over by name: compose does the same.
			"HostConfig.Binds",
			# Assigned by Docker on a network where none was asked for.
			f"NetworkSettings.Networks.{PREFIX}net2.MacAddress",
		))
		assert not found, "cambió al actualizar:\n" + "\n".join(f"  {k}: {a!r} -> {b!r}" for k, (a, b) in found.items())
		binds = after.attrs["HostConfig"]["Binds"]
		assert f"{PREFIX}vol:/data:rw" in binds and any(b.endswith(":/anon:rw") for b in binds), binds
	finally:
		cleanup()


def test_the_compose_of_a_container_rebuilds_it():
	"""
	/compose, round trip: generate the file, delete the container, `compose
	up` it, and compare. What differs is what the file failed to carry.
	"""
	from compose_generator import ComposeGenerator
	_setup()
	try:
		container = _full_container()
		before = container.attrs
		document = ComposeGenerator(container.name, docker_update.extract_container_config(container)).to_yaml()
		container.remove(force=True)
		directory = tempfile.mkdtemp()
		with open(os.path.join(directory, "compose.yaml"), "w") as handle:
			handle.write(document)
		done = subprocess.run(["docker", "compose", "-p", "dcbtest", "up", "-d"],
								cwd=directory, capture_output=True, text=True)
		assert done.returncode == 0, done.stderr + "\n" + document
		after = fetch("full").attrs
		# Compose 2.29 gives the network mode as the network's id, and Docker
		# 25 to 28 then leave Config.MacAddress empty: the MAC is on the
		# endpoint, looked at below.
		by_id = after["HostConfig"]["NetworkMode"] == client.networks.get(f"{PREFIX}net1").id
		if before["Config"].get("MacAddress"):
			assert after["NetworkSettings"]["Networks"][f"{PREFIX}net1"]["MacAddress"] == before["Config"]["MacAddress"]
		found = differences(before, after, allowed=(("HostConfig.NetworkMode", "Config.MacAddress") if by_id else ()) + (
			# Compose's own bookkeeping.
			"Config.Labels.com.docker.compose",
			# The same mounts, written the way compose writes them: the
			# read-only volume as a bind, the anonymous one as a mount.
			"HostConfig.Binds", "HostConfig.Mounts",
			# Compose spells capabilities with their prefix.
			"HostConfig.CapAdd", "HostConfig.CapDrop",
			# `-P` has no compose equivalent; the ports are under `expose`.
			"HostConfig.PublishAllPorts",
			# Compose adds the service name as an alias on every network.
			f"NetworkSettings.Networks.{PREFIX}net1.Aliases", f"NetworkSettings.Networks.{PREFIX}net2.Aliases",
			# The inspect output cannot tell a MAC that was set from one that
			# was assigned, and writing it would pin the assigned ones.
			f"NetworkSettings.Networks.{PREFIX}net1.MacAddress", f"NetworkSettings.Networks.{PREFIX}net2.MacAddress",
		))
		assert not found, "no sobrevivió al compose:\n" + "\n".join(
			f"  {k}: {a!r} -> {b!r}" for k, (a, b) in found.items()) + "\n" + document
	finally:
		cleanup()


def test_a_second_compose_keeps_the_main_network_and_its_mac():
	"""
	/compose, `up`, and /compose again, on a container whose main network
	sorts after its other one, with a MAC set by hand. Compose took the
	first by name for the primary: the MAC came back on another interface,
	or, written under its own network, the second /compose had lost it.

	Not on Docker 29, which never says a MAC was set by hand, nor on Docker
	28 after a Compose that gives the network mode as an id (2.29), which
	has it not say it either. Docker 25 to 27 still tell it by the MAC
	itself, theirs coming from the address. And 23 and 24 do not put it on
	after one of those Compose, whoever writes the file: they only do it on a
	network given by its name.
	"""
	from compose_generator import ComposeGenerator
	_setup()
	try:
		publish("1")
		for name, subnet in (("zlan", "172.31.240.0/24"), ("app", "172.31.241.0/24")):
			client.networks.create(f"{PREFIX}{name}", labels=LABEL, ipam=docker.types.IPAMConfig(
				pool_configs=[docker.types.IPAMPool(subnet=subnet)]))
		mac = "02:42:ac:1f:f0:0a"
		for command in (["run", "-d", "--label", "dcbtest=1", "--name", f"{PREFIX}twice", "--network", f"{PREFIX}zlan",
						 "--mac-address", mac, f"{IMAGE}:latest"],
						["network", "connect", f"{PREFIX}app", f"{PREFIX}twice"]):
			done = subprocess.run(["docker", *command], capture_output=True, text=True)
			assert done.returncode == 0, (command, done.stderr)
		# Whether the next /compose has nowhere to read the MAC from.
		mac_unsaid = not docker.utils.version_lt(client.api._version, "1.52")
		for generation in (1, 2):
			container = fetch("twice")
			document = ComposeGenerator(container.name, docker_update.extract_container_config(container)).to_yaml()
			container.remove(force=True)
			directory = tempfile.mkdtemp()
			with open(os.path.join(directory, "compose.yaml"), "w") as handle:
				handle.write(document)
			done = subprocess.run(["docker", "compose", "-p", "dcbtest", "up", "-d"],
									cwd=directory, capture_output=True, text=True)
			assert done.returncode == 0, done.stderr + "\n" + document
			after = fetch("twice").attrs
			mode = after["HostConfig"]["NetworkMode"]
			by_id = mode == client.networks.get(f"{PREFIX}zlan").id
			assert mode == f"{PREFIX}zlan" or by_id, (generation, mode, document)
			if not mac_unsaid and not (by_id and _before_api("1.44")):
				assert after["NetworkSettings"]["Networks"][f"{PREFIX}zlan"]["MacAddress"] == mac, (generation, document)
				assert after["NetworkSettings"]["Networks"][f"{PREFIX}app"]["MacAddress"] != mac, (generation, document)
			mac_unsaid = mac_unsaid or (by_id and not docker.utils.version_lt(client.api._version, "1.48"))
	finally:
		cleanup()


def test_the_data_in_a_volume_the_image_declares_survives():
	"""postgres, mariadb, mongo: a VOLUME nobody mapped holds the database."""
	_setup()
	try:
		publish("1", "VOLUME /db")
		container = run("db")
		container.exec_run(["sh", "-c", "echo precious > /db/data"])
		publish("2", "VOLUME /db")
		result, errors = update(container)
		assert result == "updated_container", (result, errors)
		assert fetch("db").exec_run(["cat", "/db/data"]).output == b"precious\n"
	finally:
		cleanup()


def test_the_new_images_defaults_replace_the_old_ones():
	"""
	CMD, HEALTHCHECK, ENV and LABEL that came from the image are the image's:
	pinning the old ones on the new container is how updates boot-loop.
	"""
	_setup()
	try:
		publish("1", "HEALTHCHECK --interval=30s CMD true")
		container = run("defaults")
		publish("2", "HEALTHCHECK --interval=7s CMD true",
				cmd='["sh", "-c", "trap \'exit 0\' TERM; sleep 4242 & wait"]')
		result, errors = update(container)
		assert result == "updated_container", (result, errors)
		config = fetch("defaults").attrs["Config"]
		assert "4242" in " ".join(config["Cmd"]), config["Cmd"]
		assert config["Healthcheck"]["Interval"] == 7_000_000_000, config["Healthcheck"]
		assert "APP_VERSION=2" in config["Env"] and "APP_VERSION=1" not in config["Env"]
	finally:
		cleanup()


def test_a_stopped_container_stays_stopped_and_a_created_one_unstarted():
	"""
	And a stopped one keeps the MAC set by hand, which a stopped container
	does not report on its endpoints: a stopped Pi-hole on macvlan lost its
	DHCP reservation on the first update.
	"""
	_setup()
	try:
		publish("1")
		stopped = run("stopped")
		stopped.stop(timeout=0)
		created = client.containers.create(f"{IMAGE}:latest", name=f"{PREFIX}created", labels=LABEL)
		client.networks.create(f"{PREFIX}stopnet", labels=LABEL, ipam=docker.types.IPAMConfig(
			pool_configs=[docker.types.IPAMPool(subnet="172.31.236.0/24")]))
		mac = "02:42:ac:1f:ec:63"
		done = subprocess.run(["docker", "run", "-d", "--label", "dcbtest=1", "--name", f"{PREFIX}stoppedmac",
								# With a fixed IP the MAC has to go on the endpoint, and the
								# create cannot fall back on the container's own field.
								"--network", f"{PREFIX}stopnet", "--ip", "172.31.236.10", "--mac-address", mac, f"{IMAGE}:latest"],
								capture_output=True, text=True)
		assert done.returncode == 0, done.stderr
		fetch("stoppedmac").stop(timeout=0)
		publish("2")
		for container in (stopped, created, fetch("stoppedmac")):
			result, errors = update(container)
			assert result == "updated_container", (container.name, result, errors)
		# A stopped container comes back created: it was never started, which
		# is what matters.
		assert fetch("stopped").status in ("created", "exited"), fetch("stopped").status
		assert fetch("created").status == "created", fetch("created").status
		again = fetch("stoppedmac")
		assert again.status in ("created", "exited"), again.status
		again.start()
		again.reload()
		assert again.attrs["NetworkSettings"]["Networks"][f"{PREFIX}stopnet"]["MacAddress"] == mac, again.attrs["NetworkSettings"]
	finally:
		cleanup()


def test_a_new_image_that_dies_on_start_is_rolled_back():
	_setup()
	try:
		publish("1")
		container = run("dies")
		original = container.id
		publish("2", cmd='["sh", "-c", "exit 3"]')
		result, errors = update(container)
		assert result == "error_updating_container", result
		back = fetch("dies")
		assert back.id == original and back.status == "running", (back.id[:12], back.status)
		names = [c.name for c in client.containers.list(all=True, filters={"label": "dcbtest=1"})]
		assert f"{PREFIX}dies_old" not in names, names
	finally:
		cleanup()


def test_a_failed_pull_touches_nothing():
	_setup()
	try:
		publish("1")
		container = run("pull")
		result, errors = update(container, tag="does-not-exist")
		assert result == "error_updating_container", result
		back = fetch("pull")
		assert back.id == container.id and back.status == "running"
	finally:
		cleanup()


def test_a_tag_change_moves_to_that_tag():
	_setup()
	try:
		publish("1")
		container = run("tag")
		publish("2", tag="v2")
		result, errors = update(container, tag="v2")
		assert result == "updated_container", (result, errors)
		back = fetch("tag")
		assert back.attrs["Config"]["Image"] == f"{IMAGE}:v2", back.attrs["Config"]["Image"]
		assert "APP_VERSION=2" in back.attrs["Config"]["Env"]
	finally:
		cleanup()


def test_host_none_and_container_network_modes_survive():
	_setup()
	try:
		publish("1")
		host = run("host", network_mode="host")
		none = run("none", network_mode="none")
		parent = run("parent")
		sidecar = run("sidecar", network_mode=f"container:{parent.id}")
		publish("2")
		for container in (host, none, sidecar):
			result, errors = update(container)
			assert result == "updated_container", (container.name, result, errors)
		assert fetch("host").attrs["HostConfig"]["NetworkMode"] == "host"
		assert fetch("none").attrs["HostConfig"]["NetworkMode"] == "none"
		assert fetch("sidecar").attrs["HostConfig"]["NetworkMode"] == f"container:{parent.id}"
		assert fetch("sidecar").status == "running"
	finally:
		cleanup()


def test_a_container_started_with_rm_is_refused_not_lost():
	"""Stopping it deletes it, and with it any chance of a rollback."""
	_setup()
	try:
		publish("1")
		container = run("rm", auto_remove=True)
		publish("2")
		result, errors = update(container)
		assert result == "error_update_auto_remove", result
		back = fetch("rm")
		assert back.id == container.id and back.status == "running"
	finally:
		cleanup()


# --- Through the bot ----------------------------------------------------------
#
# The same update, from the entry point a button reaches, with Telegram
# replaced by a list: what is around docker_update — Compose dependents,
# namespace sharers, the messages — only exists up there.

_bot = None


def _words(message):
	"""A message without its markup."""
	return re.sub(r"<[^>]+>", "", message)


def _load():
	global _bot
	if _bot is None:
		core, _, _ = harness.load_bot(real_docker=True)
		_bot = core
	core = _bot
	sent = []

	class Sent:
		def __init__(self, n):
			self.message_id = n
			self.chat = type("Chat", (), {"id": 1})()

	def send(message=None, **kwargs):
		sent.append(message)
		return Sent(len(sent))

	core.send_message = send
	core.send_message_to_notification_channel = send
	core.edit_message_text = lambda *a, **k: None
	core.delete_message = lambda *a, **k: None
	return core, sent


def _ref(core, container):
	return core.make_ref(core.host_registry.local_host_id(), container.id[:core.CONTAINER_ID_LENGTH])


def _opens(core, name):
	"""A name in the result of an update: it opens the container it left, not the one it was asked for."""
	return core.buttons.link(name, f"open|{_ref(core, client.containers.get(name))}")


COMPOSE = f"""
name: dcbtest
services:
  db:
    image: {IMAGE}:latest
    container_name: {PREFIX}c-db
    labels: [dcbtest=1]
    healthcheck:
      test: ["CMD", "true"]
      interval: 1s
  web:
    image: {IMAGE}:latest
    container_name: {PREFIX}c-web
    labels: [dcbtest=1]
    depends_on:
      db:
        condition: service_healthy
  vpn:
    image: {IMAGE}:latest
    container_name: {PREFIX}c-vpn
    labels: [dcbtest=1]
  app:
    image: {IMAGE}:latest
    container_name: {PREFIX}c-app
    labels: [dcbtest=1]
    network_mode: "service:vpn"
"""


def _compose_up():
	directory = tempfile.mkdtemp()
	with open(os.path.join(directory, "compose.yaml"), "w") as handle:
		handle.write(COMPOSE)
	done = subprocess.run(["docker", "compose", "-p", "dcbtest", "up", "-d", "--wait"],
							cwd=directory, capture_output=True, text=True)
	assert done.returncode == 0, done.stderr


def test_a_compose_dependent_is_restarted_after_its_parent_is_healthy():
	_setup()
	core, sent = _load()
	try:
		publish("1")
		_compose_up()
		web_started = fetch("c-web").attrs["State"]["StartedAt"]
		publish("2")
		db = fetch("c-db")
		ok, result = core.perform_container_update(_ref(core, db), db.name)
		assert ok, (result, sent)
		web = fetch("c-web")
		assert web.status == "running" and web.attrs["State"]["StartedAt"] != web_started, web.status
		assert fetch("c-db").id != db.id
	finally:
		cleanup()


def test_a_compose_service_on_anothers_network_follows_it():
	"""`network_mode: service:vpn`: updating vpn must take app with it."""
	_setup()
	core, sent = _load()
	try:
		publish("1")
		_compose_up()
		publish("2")
		vpn = fetch("c-vpn")
		ok, result = core.perform_container_update(_ref(core, vpn), vpn.name)
		assert ok, (result, sent)
		new_vpn, app = fetch("c-vpn"), fetch("c-app")
		assert app.attrs["HostConfig"]["NetworkMode"] == f"container:{new_vpn.id}", app.attrs["HostConfig"]["NetworkMode"]
		assert app.status == "running", app.status
	finally:
		cleanup()


def test_a_container_on_anothers_network_outside_compose_follows_it():
	"""`--network container:vpn` by hand, gluetun-style: no Compose to say so."""
	_setup()
	core, sent = _load()
	try:
		publish("1")
		vpn = run("vpn")
		app = run("app", network_mode=f"container:{vpn.id}")
		publish("2")
		ok, result = core.perform_container_update(_ref(core, vpn), vpn.name)
		assert ok, (result, sent)
		new_vpn, app = fetch("vpn"), fetch("app")
		assert new_vpn.id != vpn.id
		assert app.attrs["HostConfig"]["NetworkMode"] == f"container:{new_vpn.id}", app.attrs["HostConfig"]["NetworkMode"]
		assert app.status == "running", app.status
	finally:
		cleanup()


def test_the_apps_behind_a_vpn_stay_on_their_version():
	"""
	They are created again when it is updated, for their network, and it was
	by their tag: with the update check having pulled the new image onto it,
	they went up a version too, and only the VPN was named.
	"""
	_setup()
	core, sent = _load()
	try:
		old = publish("1")
		vpn = run("vpn")
		app = run("app", network_mode=f"container:{vpn.id}")
		assert app.image.id == vpn.image.id
		old = app.image.id
		publish("2")
		# What the check for updates does.
		new = client.images.pull(f"{IMAGE}:latest").id
		assert new != old
		ok, result = core.perform_container_update(_ref(core, vpn), vpn.name)
		assert ok, (result, sent)
		vpn, app = fetch("vpn"), fetch("app")
		assert vpn.image.id == new and app.image.id == old, (vpn.image.id, app.image.id, old, new)
		assert app.attrs["HostConfig"]["NetworkMode"] == f"container:{vpn.id}" and app.status == "running"
		assert app.attrs["Config"]["Image"] == f"{IMAGE}:latest" and client.images.get(f"{IMAGE}:latest").id == new
	finally:
		cleanup()


def test_a_cleared_entrypoint_stays_cleared():
	"""Docker says nothing of it but its absence, and the updated container took the image's."""
	from compose_generator import ComposeGenerator
	_setup()
	try:
		entrypoint = 'ENTRYPOINT ["/bin/echo", "soy la imagen"]'
		publish("1", entrypoint)
		label = ["--label", "dcbtest=1"]
		for name, extra in (("cleared", ["--entrypoint", ""]), ("asitis", [])):
			done = subprocess.run(["docker", "run", "-d", *label, "--name", PREFIX + name, *extra, f"{IMAGE}:latest",
									"sleep", "300"], capture_output=True, text=True)
			assert done.returncode == 0, done.stderr
		document = ComposeGenerator("cleared", docker_update.extract_container_config(fetch("cleared"))).to_yaml()
		assert "entrypoint: []" in document, document
		publish("2", entrypoint)
		result, errors = update(fetch("cleared"))
		assert result == "updated_container", (result, errors)
		after = fetch("cleared")
		assert after.status == "running" and not [part for part in after.attrs["Config"]["Entrypoint"] or [] if part], after.attrs["Config"]["Entrypoint"]
		assert after.attrs["Config"]["Labels"]["app.version"] == "2"
		assert docker_update.extract_container_config(fetch("asitis"))["entrypoint"] is None
	finally:
		cleanup()


def test_a_single_update_through_the_bot_ends_in_its_summary():
	_setup()
	core, sent = _load()
	try:
		core.store.set("bot.extended_messages", False)
		publish("1")
		container = run("single")
		publish("2")
		core.update_container(_ref(core, container), container.name)
		# The test image is called `app` and sets APP_VERSION: the variable
		# named after the image, which is how official images say it.
		assert sent[-1] == (core.get_text("updated_one") + f"\n<table>\n<tr><td>{_opens(core, container.name)}</td>"
							"<td>1 → <b>2</b></td></tr>\n</table>"), sent
		assert fetch("single").id != container.id
	finally:
		cleanup()


def test_the_tags_of_a_private_registry_are_listed_newest_first():
	"""A registry on the user's own machine, the kind Docker Hub's API cannot see."""
	_setup()
	core, _ = _load()
	try:
		# A repository of its own: the registry outlives each test, and the
		# others push tags of their own to IMAGE.
		repository = f"{IMAGE}-tags"
		for tag in ("1.9", "1.10", "latest"):
			publish("1", tag=tag, image=repository)
		tags = core.get_docker_tags(repository)
		assert tags == ["1.10", "1.9", "latest"], tags
	finally:
		cleanup()


# --- The strangest compose files we could write ------------------------------

MONSTER = f"""
name: dcbtest
x-base: &base
  image: {IMAGE}:latest
  labels: [dcbtest=1]

networks:
  v6:
    enable_ipv6: true
    labels: [dcbtest=1]
    ipam:
      config:
        - subnet: 172.31.240.0/24
        - subnet: fd00:dcb::/64
  back:
    labels: [dcbtest=1]
    internal: true

volumes:
  sub:
    external: true
    name: {PREFIX}sub

secrets:
  s1:
    file: ./secret.txt

services:
  volsrc:
    <<: *base
    container_name: {PREFIX}volsrc
    volumes: ["/shared"]
  volfrom:
    <<: *base
    container_name: {PREFIX}volfrom
    volumes_from: [volsrc]
  subpath:
    <<: *base
    container_name: {PREFIX}subpath
    volumes:
      - type: volume
        source: sub
        target: /sub
        volume: {{subpath: inner, nocopy: true}}
  tmpfsmode:
    <<: *base
    container_name: {PREFIX}tmpfsmode
    read_only: true
    volumes:
      - type: tmpfs
        target: /cache
        tmpfs: {{size: 1048576, mode: 0700}}
  bindprop:
    <<: *base
    container_name: {PREFIX}bindprop
    volumes:
      - type: bind
        source: ./bindsrc
        target: /bind
        read_only: true
        bind: {{propagation: rprivate}}
  ports:
    <<: *base
    container_name: {PREFIX}ports
    # Below 32768, out of Linux's ephemeral range: in it, any outgoing
    # connection on the runner could hold one, and compose failed with
    # "address already in use".
    ports:
      - "127.0.0.1:25101-25103:8001-8003"
      - "25104:80"
      - "25105:80"
      - "25106:53/udp"
      - "25106:53/tcp"
  v6:
    <<: *base
    container_name: {PREFIX}v6
    networks:
      v6:
        ipv4_address: 172.31.240.50
        ipv6_address: fd00:dcb::50
        aliases: [six]
      back:
        aliases: [backend]
  nohealth:
    <<: *base
    container_name: {PREFIX}nohealth
    healthcheck: {{disable: true}}
  shareipc:
    <<: *base
    container_name: {PREFIX}shareipc
    ipc: shareable
  ipcchild:
    <<: *base
    container_name: {PREFIX}ipcchild
    ipc: "service:shareipc"
    pid: "service:shareipc"
  linked:
    <<: *base
    container_name: {PREFIX}linked
    links: ["volsrc:legacyalias"]
  misc:
    <<: *base
    container_name: {PREFIX}misc
    annotations: {{com.example.note: "hola"}}
    cgroup: host
    extra_hosts: ["gw:host-gateway"]
    logging: {{driver: local, options: {{max-size: 2m}}}}
    stop_signal: SIGUSR1
    stop_grace_period: 1m30s
    entrypoint: ["sh", "-c"]
    command: ["trap 'exit 0' TERM USR1; sleep 3600 & wait"]
    init: true
    domainname: example.test
    mac_address: "02:42:ac:11:00:99"
    secrets: [s1]
    cpuset: "0"
    memswap_limit: 256m
    mem_limit: 128m
    cap_add: [ALL]
    security_opt: ["seccomp=unconfined", "apparmor=unconfined"]
    device_cgroup_rules: ["c 1:3 mr"]
    environment:
      MULTI: "line1\\nline2"
      EQUALS: "a=b=c"
      EMPTY: ""
  scaled:
    <<: *base
    deploy: {{replicas: 2}}
"""


def _before_api(version):
	"""Whether this Docker is older than the one that brought that API: 1.42 is 23, 1.44 is 25, 1.45 is 26."""
	return docker.utils.version_lt(client.api._version, version)


def _monster():
	"""MONSTER and how many containers it makes, without what this Docker, and the Compose of its day, do not know."""
	document, containers = MONSTER, 14
	if _before_api("1.45"):
		# A volume's subpath came with 26.
		document, containers = document[:document.index("  subpath:\n")] + document[document.index("  tmpfsmode:\n"):], 13
	if _before_api("1.42"):
		document = "".join(line for line in document.splitlines(True) if "annotations:" not in line)
	return document, containers


def _compose_project(document, extra_files=None):
	"""Writes a compose project to a temporary directory and brings it up."""
	directory = tempfile.mkdtemp()
	for name, content in (extra_files or {}).items():
		path = os.path.join(directory, name)
		os.makedirs(os.path.dirname(path), exist_ok=True)
		with open(path, "w") as handle:
			handle.write(content)
	with open(os.path.join(directory, "compose.yaml"), "w") as handle:
		handle.write(document)
	done = subprocess.run(["docker", "compose", "-p", "dcbtest", "up", "-d", "--wait"],
							cwd=directory, capture_output=True, text=True)
	if done.returncode != 0 and "has no healthcheck configured" in done.stderr:
		# Compose 2 takes a service whose healthcheck is disabled for one that
		# never says it is healthy, and gives up on `--wait`; Compose 5 waits
		# for it to run. Everything is up by then: waited for here instead.
		_wait_for_project()
		return directory
	assert done.returncode == 0, done.stderr
	return directory


def _wait_for_project(seconds=120):
	"""Until every container of the project runs, and is healthy if it says."""
	deadline = time.time() + seconds
	while time.time() < deadline:
		states = [c.attrs.get("State") or {} for c in _project_containers().values()]
		if states and all(state.get("Status") == "running"
							and (state.get("Health") or {}).get("Status", "healthy") == "healthy"
							for state in states):
			return
		time.sleep(1)
	raise AssertionError("el proyecto no llegó a arrancar entero")


def _project_containers():
	return {c.name: c for c in client.containers.list(
		all=True, filters={"label": "com.docker.compose.project=dcbtest"})}


def test_every_service_of_a_monstrous_compose_survives_its_update():
	"""
	One compose file with everything strange we could find: volumes_from, a
	volume subpath, a tmpfs with a mode, read-only binds with propagation,
	port ranges and a port published twice, IPv4+IPv6 static addresses on two
	networks, a disabled healthcheck, shared IPC and PID namespaces, legacy
	links, annotations, the host's cgroup namespace, host-gateway, the local
	log driver, a 90 s grace period, secrets, cpusets, a service scaled to
	two. Each is updated through the bot, and each has to come back the way
	it was. Found here: links failed every update; subpath, tmpfs mode,
	create_host_path and annotations were dropped.

	Not covered on purpose: compose's `configs:` with inline `content:`.
	Compose copies that file into the container after creating it and keeps
	no record of having done so; a recreation cannot know it is there.
	"""
	_setup()
	core, sent = _load()
	try:
		client.volumes.create(f"{PREFIX}sub", labels=LABEL)
		client.containers.run(BASE, ["mkdir", "-p", "/v/inner"], remove=True,
								volumes={f"{PREFIX}sub": {"bind": "/v", "mode": "rw"}})
		publish("1")
		monster, containers = _monster()
		_compose_project(monster, {"secret.txt": "s3cr3t\n", "bindsrc/f": "hi\n"})
		before = {name: c.attrs for name, c in _project_containers().items()}
		assert len(before) == containers, sorted(before)
		publish("2")
		failed = []
		for name in sorted(before):
			container = client.containers.get(name)
			ok, result = core.perform_container_update(_ref(core, container), name, send_fn=sent.append)
			if not ok:
				failed.append((name, result))
		assert not failed, failed
		found = {}
		for name, attrs in before.items():
			after = client.containers.get(name)
			assert after.status == "running", (name, after.status)
			diff = differences(attrs, carried_anonymous_mounts(attrs, after.attrs), allowed=(
				"Config.Labels.com.docker.compose", "HostConfig.Binds",
				# Compose leaves the hostname to Docker: the short id, new.
				"Config.Hostname",
				# Follow the new shareipc, as they must.
				"HostConfig.IpcMode", "HostConfig.PidMode",
				# By name now, which survives the donor being recreated.
				"HostConfig.VolumesFrom",
			))
			diff = {k: v for k, v in diff.items() if not (k.startswith("NetworkSettings.Networks.") and k.endswith(".MacAddress"))
					or name == f"{PREFIX}misc"}
			if diff:
				found[name] = diff
		assert not found, "\n".join(f"{n}:\n" + "\n".join(f"  {k}: {a!r} -> {b!r}" for k, (a, b) in d.items())
									for n, d in found.items())
		# And the namespaces were followed to the new container, not left
		# pointing at the one that is gone.
		share = client.containers.get(f"{PREFIX}shareipc")
		child = client.containers.get(f"{PREFIX}ipcchild").attrs["HostConfig"]
		assert child["IpcMode"] == child["PidMode"] == f"container:{share.id}", child["IpcMode"]
		volfrom = client.containers.get(f"{PREFIX}volfrom").attrs["HostConfig"]["VolumesFrom"]
		assert volfrom == [f"{PREFIX}volsrc"], volfrom
	finally:
		cleanup()


def test_a_container_forced_to_another_platform_keeps_it():
	"""
	`platform: linux/amd64` on an ARM machine — or a 32-bit image on a 64-bit
	Pi. The pull asked for the host's platform, and the update turned an
	x86_64 container into an aarch64 one without a word.
	"""
	_setup()
	# With the classic image store, pulling the other platform moves the tag
	# itself to it, and every test after this one —and the developer's own
	# alpine— went on running emulated. The image it pointed at is still
	# there, untagged: it is tagged back.
	native = client.images.get(BASE).id
	try:
		architecture = client.info()["Architecture"]
		foreign = "linux/arm64" if architecture in ("x86_64", "amd64") else "linux/amd64"
		expected = b"aarch64\n" if foreign == "linux/arm64" else b"x86_64\n"
		client.images.pull(BASE, platform=foreign)
		container = client.containers.run(BASE, ["sleep", "300"], name=f"{PREFIX}foreign", detach=True,
											platform=foreign, labels=LABEL)
		assert container.exec_run(["uname", "-m"]).output == expected
		result, errors = update(container)
		assert result == "updated_container", (result, errors)
		assert fetch("foreign").exec_run(["uname", "-m"]).output == expected, "cambió de arquitectura"
	finally:
		cleanup()
		if client.images.get(BASE).id != native:
			repository, tag = BASE.rsplit(":", 1)
			client.api.tag(native, repository, tag)


def test_a_one_shot_job_runs_again_and_its_dependents_do_not_wait_for_nothing():
	"""
	A migration with `service_completed_successfully` dependents. Its update
	left it created and not started, and the bot waited three minutes for it
	to finish, with the dependents down, while the migration never ran on
	its new image.
	"""
	_setup()
	core, sent = _load()
	try:
		publish("1")
		_compose_project(f"""
name: dcbtest
services:
  migrate:
    image: {IMAGE}:latest
    container_name: {PREFIX}migrate
    labels: [dcbtest=1]
    command: ["sh", "-c", "echo migrated $$APP_VERSION"]
  api:
    image: {IMAGE}:latest
    container_name: {PREFIX}api
    labels: [dcbtest=1]
    depends_on:
      migrate: {{condition: service_completed_successfully}}
""")
		publish("2")
		migrate = fetch("migrate")
		started = time.time()
		ok, result = core.perform_container_update(_ref(core, migrate), migrate.name, send_fn=sent.append)
		assert ok, result
		assert time.time() - started < 60, f"tardó {time.time() - started:.0f}s"
		after = fetch("migrate")
		assert after.attrs["State"]["ExitCode"] == 0 and b"migrated 2" in after.logs(), after.logs()
		assert fetch("api").status == "running"
	finally:
		cleanup()


def test_a_dependent_the_user_stopped_stays_stopped():
	_setup()
	core, sent = _load()
	try:
		publish("1")
		_compose_project(f"""
name: dcbtest
services:
  db: {{image: "{IMAGE}:latest", container_name: {PREFIX}db, labels: [dcbtest=1]}}
  web: {{image: "{IMAGE}:latest", container_name: {PREFIX}web, labels: [dcbtest=1], depends_on: [db]}}
  worker: {{image: "{IMAGE}:latest", container_name: {PREFIX}worker, labels: [dcbtest=1], depends_on: [db]}}
""")
		fetch("web").stop()
		worker_started = fetch("worker").attrs["State"]["StartedAt"]
		publish("2")
		db = fetch("db")
		ok, result = core.perform_container_update(_ref(core, db), db.name, send_fn=sent.append)
		assert ok, result
		assert fetch("web").status == "exited", "se arrancó un contenedor que estaba parado"
		worker = fetch("worker")
		assert worker.status == "running" and worker.attrs["State"]["StartedAt"] != worker_started
	finally:
		cleanup()


def test_the_bot_is_never_restarted_as_a_dependent_of_its_proxy():
	"""
	docker-socket-proxy with the bot depending on it. Restarting dependents
	stopped the bot — which, for real, is the bot ending its own process,
	with nothing left to start it again.
	"""
	_setup()
	core, sent = _load()
	try:
		publish("1")
		_compose_project(f"""
name: dcbtest
services:
  proxy: {{image: "{IMAGE}:latest", container_name: {PREFIX}proxy, labels: [dcbtest=1]}}
  bot:
    image: "{IMAGE}:latest"
    container_name: {core.CONTAINER_NAME}
    labels: [dcbtest=1]
    depends_on: [proxy]
""")
		bot_started = client.containers.get(core.CONTAINER_NAME).attrs["State"]["StartedAt"]
		publish("2")
		proxy = fetch("proxy")
		ok, result = core.perform_container_update(_ref(core, proxy), proxy.name, send_fn=sent.append)
		assert ok, result
		assert client.containers.get(core.CONTAINER_NAME).attrs["State"]["StartedAt"] == bot_started, \
			"el bot se reinició a sí mismo"
	finally:
		cleanup()


def test_what_the_bot_shares_a_network_with_is_not_updated():
	"""The bot behind gluetun: following the VPN into its new namespace would kill it."""
	_setup()
	core, sent = _load()
	try:
		publish("1")
		vpn = run("vpn")
		client.containers.run(f"{IMAGE}:latest", name=core.CONTAINER_NAME, detach=True, labels=LABEL,
								network_mode=f"container:{vpn.id}")
		publish("2")
		ok, result = core.perform_container_update(_ref(core, vpn), vpn.name, send_fn=sent.append)
		assert not ok and result == core.get_text("error_update_bot_shares_namespace", vpn.name), result
		assert fetch("vpn").id == vpn.id, "se actualizó igualmente"
	finally:
		cleanup()


def test_one_that_might_be_the_bot_is_not_updated_when_the_bot_does_not_know_itself():
	"""It was stopped as any other, and the bot with it: off, until someone started it by hand."""
	image = f"{REGISTRY}/dcbtest/docker-controller-bot"
	_setup()
	core, sent = _load()
	ids, name = core.own_container_ids, core.CONTAINER_NAME
	core.own_container_ids, core.CONTAINER_NAME = lambda *args: [], None
	core.forget_own_container()
	try:
		publish("1")
		publish("1", image=image)
		container = client.containers.run(f"{image}:latest", name=f"{PREFIX}maybe", detach=True, labels=LABEL)
		other = run("other")
		publish("2", image=image)
		publish("2")
		core.update_containers([(_ref(core, container), container.name), (_ref(core, other), other.name)])
		assert fetch("maybe").id == container.id and fetch("maybe").status == "running", sent
		assert fetch("other").id != other.id, "los demás sí"
		assert core.get_text("error_update_maybe_the_bot", "").split("\n")[1] in sent[-1], sent[-1]
		# Nor does a pass try it, to be turned down every time: it is announced.
		client.containers.get(container.name).remove(force=True)
		publish("1", image=image)
		client.containers.run(f"{image}:latest", name=f"{PREFIX}maybe", detach=True, labels=dict(LABEL, **{"DCB-Auto-Update": ""}))
		publish("2", image=image)
		monitor = core.DockerUpdateMonitor()
		sent.clear()
		monitor._check_fleet(cold_cache=False)
		assert monitor._auto_targets == [] and any(core.get_text("available_updates", 1) in (said or "") for said in sent), sent
	finally:
		core.own_container_ids, core.CONTAINER_NAME = ids, name
		core.forget_own_container()
		cleanup()


def test_a_batch_with_a_vpn_and_what_runs_behind_it_updates_both():
	"""
	Updating `vpn` recreates `app`, so `app`'s reference in the batch points
	at a container that is gone: it was reported failed, though it was not.
	"""
	_setup()
	core, sent = _load()
	try:
		core.store.set("bot.extended_messages", False)
		publish("1")
		vpn = run("vpn")
		app = run("app", network_mode=f"container:{vpn.id}")
		publish("2")
		core.update_containers([(_ref(core, vpn), vpn.name), (_ref(core, app), app.name)])
		assert sent[-1].startswith(core.get_text("updated_batch", 2, 2)), sent[-1]
		assert "APP_VERSION=2" in fetch("app").attrs["Config"]["Env"]
	finally:
		cleanup()


def test_a_batch_deletes_the_old_image_its_containers_shared_once_it_is_over():
	"""
	Deleted at the end of each update, the old image held the batch up on a
	slow disk: Docker took longer than the client's thirty seconds, and the
	next update hung behind it. It is deleted now once the batch is over, in
	the background — once, though both containers ran it: the first update's
	attempt failed before, the second one still used it.
	"""
	_setup()
	core, sent = _load()
	real_perform = core.perform_container_update

	def present(image_id):
		try:
			client.images.get(image_id)
			return True
		except docker.errors.ImageNotFound:
			return False

	try:
		core.store.set("bot.extended_messages", False)
		old = publish("7.0")
		first, second = run("img-a"), run("img-b")
		new = publish("7.1")
		seen, left = [], []

		def perform(*args, **kwargs):
			outcome = real_perform(*args, **kwargs)
			seen.append(present(old))
			left.append(outcome.ref)
			return outcome

		core.perform_container_update = perform
		core.update_containers([(_ref(core, first), first.name), (_ref(core, second), second.name)])
		assert seen == [True, True], f"se borró la imagen vieja en mitad del lote: {seen}"
		# Which container each one is now, for its name in the result to open it.
		assert left == [_ref(core, fetch("img-a")), _ref(core, fetch("img-b"))] and _ref(core, first) not in left, left
		assert sent[-1].startswith(core.get_text("updated_batch", 2, 2)), sent[-1]

		deadline = time.time() + 60
		while time.time() < deadline and any(t.name == "old-images" for t in threading.enumerate()):
			time.sleep(0.2)
		assert not present(old), "la imagen vieja sigue ahí"
		assert fetch("img-a").image.id == new and fetch("img-b").image.id == new
	finally:
		core.perform_container_update = real_perform
		cleanup()


def _uplink():
	"""
	The interface of the default route where the daemon runs, to hang the
	macvlan network from. Asked from a container on the host network, since
	the daemon may be in another machine or in dind: GitHub's ubuntu-24.04
	runners have it as eth0 on some machines and enp39s0 on others. Docker
	Desktop's VM keeps its default route out of the main table, so without
	one it is the first interface backed by a device.
	"""
	script = ('awk \'$2 == "00000000" { print $1; exit }\' /proc/net/route;'
			  ' for d in /sys/class/net/*/device; do basename "${d%/device}"; done')
	done = subprocess.run(["docker", "run", "--rm", "--label", "dcbtest=1", "--network", "host", BASE,
						   "sh", "-c", script], capture_output=True, text=True)
	assert done.returncode == 0, done.stderr
	found = done.stdout.split()
	assert found and found[0] != "*", done.stdout
	return found[0]


def test_docker_run_oddities_survive_their_update():
	"""
	`--link` on the default bridge, macvlan with a fixed IP and MAC, two
	networks with gateway priorities and a fixed MAC on the second, a paused
	container, `systempaths=unconfined`, a volume with driver options, an
	image mount, a main network given by its id with a fixed MAC, a second
	network whose address the update changes, and a network given by its
	short id. Found here: the gateway priorities came back 0, the second
	network's MAC was lost, the paused container came back running, /proc
	came back masked, the MAC on a network given by id was lost, the old
	address's MAC was kept on the new one, and the short id one did not
	start again.
	"""
	_setup()
	try:
		publish("1")
		image = f"{IMAGE}:latest"
		label = ["--label", "dcbtest=1"]
		commands = [
			["network", "create", *label, "-d", "macvlan", "--subnet", "192.168.250.0/24",
				"--gateway", "192.168.250.1", "-o", f"parent={_uplink()}", f"{PREFIX}mac"],
			["network", "create", *label, "--subnet", "172.31.230.0/24", f"{PREFIX}gwa"],
			["network", "create", *label, "--subnet", "172.31.231.0/24", f"{PREFIX}gwb"],
			["network", "create", *label, "--subnet", "172.31.232.0/24", f"{PREFIX}idnet"],
			["network", "create", *label, "--subnet", "172.31.233.0/24", f"{PREFIX}dyn"],
			["network", "create", *label, "--subnet", "172.31.234.0/24", f"{PREFIX}short"],
			["network", "create", *label, "--subnet", "172.31.235.0/24", f"{PREFIX}short2"],
			["run", "-d", *label, "--name", f"{PREFIX}target", image],
			["run", "-d", *label, "--name", f"{PREFIX}link", "--link", f"{PREFIX}target:tgt", image],
			["run", "-d", *label, "--name", f"{PREFIX}macvlan", "--network", f"{PREFIX}mac",
				"--ip", "192.168.250.10", "--mac-address", "02:42:c0:a8:fa:0a", image],
			["run", "-d", *label, "--name", f"{PREFIX}paused", image],
			["pause", f"{PREFIX}paused"],
			["run", "-d", *label, "--name", f"{PREFIX}sysp", "--security-opt", "systempaths=unconfined", image],
			["run", "-d", *label, "--name", f"{PREFIX}volopt", "--mount",
				"type=volume,dst=/opt/t,volume-driver=local,volume-opt=type=tmpfs,volume-opt=device=tmpfs,volume-opt=o=size=1m", image],
		]
		names = ["link", "macvlan", "paused", "sysp", "volopt"]
		# Gateway priorities and image mounts are Docker 28's (API 1.48).
		gateway_priorities = not docker.utils.version_lt(client.api._version, "1.48")
		gw_main, gw_second = (",gw-priority=10", ",gw-priority=5") if gateway_priorities else ("", "")
		if gateway_priorities:
			commands += [
				["run", "-d", *label, "--name", f"{PREFIX}gw", "--network", f"name={PREFIX}gwa,gw-priority=1",
					"--network", f"name={PREFIX}gwb,gw-priority=10,ip=172.31.231.9,mac-address=02:42:ac:1f:e7:09", image],
				["run", "-d", *label, "--name", f"{PREFIX}imgmount", "--mount", f"type=image,source={BASE},target=/img", image],
			]
			names += ["gw", "imgmount"]
		for command in commands:
			done = subprocess.run(["docker", *command], capture_output=True, text=True)
			assert done.returncode == 0, (command, done.stderr)
		# The main network given by its id, with a MAC set by hand: Docker 25
		# to 28 leave Config.MacAddress empty then, and the update took the
		# MAC for one Docker assigned.
		# A second network without a fixed IP, whose address the update
		# changes: Docker 25 to 27 make the MAC from it, and the old one kept
		# was the next container's on that address.
		# And a network given by its short id with endpoint options, which
		# Docker lists twice; created on both, it would not start.
		# Two networks in a run, and a MAC for one of them, are Docker 25's.
		later = [
			["run", "-d", *label, "--name", f"{PREFIX}holder", "--network", f"{PREFIX}dyn", image],
			["run", "-d", *label, "--name", f"{PREFIX}dyn", "--network", f"{PREFIX}gwb", image],
			["network", "connect", f"{PREFIX}dyn", f"{PREFIX}dyn"],
			["rm", "-f", "-v", f"{PREFIX}holder"],
		]
		names.append("dyn")
		several_networks = not _before_api("1.44")
		if several_networks:
			later += [
				["run", "-d", *label, "--name", f"{PREFIX}byid",
					"--network", f"name={client.networks.get(f'{PREFIX}idnet').id},mac-address=02:42:ac:1f:e8:0b",
					"--network", f"{PREFIX}gwb", image],
				["run", "-d", *label, "--name", f"{PREFIX}byshort",
					"--network", f"name={client.networks.get(f'{PREFIX}short').id[:12]},ip=172.31.234.30{gw_main}",
					"--network", f"name={PREFIX}short2,mac-address=02:aa:00:00:02:40{gw_second}", image],
			]
			names.append("byid")
		for command in later:
			done = subprocess.run(["docker", *command], capture_output=True, text=True)
			assert done.returncode == 0, (command, done.stderr)
		before = {name: fetch(name).attrs for name in names}
		publish("2")
		found = {}
		for name in names:
			result, errors = update(fetch(name))
			assert result == "updated_container", (name, result, errors)
			after = fetch(name)
			diff = differences(before[name], carried_anonymous_mounts(before[name], after.attrs), allowed=(
				# Docker's on a network without a fixed address, which Docker 25
				# to 27 make from an address that may have changed (dyn's own
				# is looked at below).
				*((f"NetworkSettings.Networks.{PREFIX}dyn.MacAddress", f"NetworkSettings.Networks.{PREFIX}gwb.MacAddress")
				  if name in ("dyn", "byid") else ()),
				"Config.AttachStdout", "Config.AttachStderr", "Config.Hostname",
				# Docker's own MAC on the default bridge.
				"NetworkSettings.Networks.bridge.MacAddress",
				# The same MAC as the default bridge's, where Docker before 29
				# repeats it: one Docker assigned is assigned anew on Docker 25
				# to 28, which would otherwise pin it as if set by hand.
				"NetworkSettings.MacAddress",
				f"NetworkSettings.Networks.{PREFIX}gwa.MacAddress",
				# The CLI consumes systempaths=unconfined; MaskedPaths carries it.
				"HostConfig.SecurityOpt"))
			if diff:
				found[name] = diff
		assert not found, "\n".join(f"{n}:\n" + "\n".join(f"  {k}: {a!r} -> {b!r}" for k, (a, b) in d.items())
									for n, d in found.items())
		assert fetch("paused").status == "paused"
		# Docker 25 to 27 make the MAC from the address, whichever it got.
		dyn = fetch("dyn").attrs["NetworkSettings"]["Networks"][f"{PREFIX}dyn"]
		if not docker.utils.version_lt(client.api._version, "1.44") and docker.utils.version_lt(client.api._version, "1.48"):
			assert docker_update._derived_from_ipv4(dyn["MacAddress"], dyn), dyn
		# On two networks Docker gives its mode as the full id, and lists the
		# first under the short id and under its name: it came back connected
		# to the second after the create, which Docker 25 to 28 do without the
		# MAC asked for, and the first lost its gateway priority.
		if not several_networks:
			return
		result, errors = update(fetch("byshort"))
		assert result == "updated_container", (result, errors)
		byshort = fetch("byshort")
		assert byshort.status == "running"
		networks = byshort.attrs["NetworkSettings"]["Networks"]
		assert networks[f"{PREFIX}short2"]["MacAddress"] == "02:aa:00:00:02:40", networks
		assert networks[f"{PREFIX}short"]["IPAMConfig"]["IPv4Address"] == "172.31.234.30", networks
		if gateway_priorities:
			assert networks[f"{PREFIX}short"].get("GwPriority") == 10, networks
	finally:
		cleanup()


def test_volumes_from_survives_its_donor_being_updated_first():
	"""
	Compose records `volumes_from` by the donor's id. Updating the donor gave
	it a new one, and every update of the borrower after that failed on a
	container that no longer existed.
	"""
	_setup()
	core, sent = _load()
	try:
		publish("1")
		_compose_project(f"""
name: dcbtest
services:
  donor: {{image: "{IMAGE}:latest", container_name: {PREFIX}donor, labels: [dcbtest=1], volumes: ["/shared"]}}
  borrower: {{image: "{IMAGE}:latest", container_name: {PREFIX}borrower, labels: [dcbtest=1], volumes_from: [donor]}}
""")
		fetch("donor").exec_run(["sh", "-c", "echo lent > /shared/f"])
		publish("2")
		for name in ("donor", "borrower"):
			container = fetch(name)
			ok, result = core.perform_container_update(_ref(core, container), container.name, send_fn=sent.append)
			assert ok, (name, result)
		assert fetch("borrower").exec_run(["cat", "/shared/f"]).output == b"lent\n"
		# And once more, now that it refers to the donor by name.
		publish("3")
		borrower = fetch("borrower")
		ok, result = core.perform_container_update(_ref(core, borrower), borrower.name, send_fn=sent.append)
		assert ok, result
	finally:
		cleanup()


def test_the_compose_of_every_monstrous_service_is_a_valid_file():
	"""/compose of each, checked by compose itself."""
	from compose_generator import ComposeGenerator
	_setup()
	try:
		client.volumes.create(f"{PREFIX}sub", labels=LABEL)
		client.containers.run(BASE, ["mkdir", "-p", "/v/inner"], remove=True,
								volumes={f"{PREFIX}sub": {"bind": "/v", "mode": "rw"}})
		publish("1")
		_compose_project(_monster()[0], {"secret.txt": "s3cr3t\n", "bindsrc/f": "hi\n"})
		invalid = {}
		for name, container in sorted(_project_containers().items()):
			document = ComposeGenerator(name, docker_update.extract_container_config(container)).to_yaml()
			directory = tempfile.mkdtemp()
			with open(os.path.join(directory, "compose.yaml"), "w") as handle:
				handle.write(document)
			done = subprocess.run(["docker", "compose", "config", "-q"], cwd=directory, capture_output=True, text=True)
			if done.returncode:
				invalid[name] = done.stderr.strip() + "\n" + document
		assert not invalid, "\n\n".join(f"{n}: {e}" for n, e in invalid.items())
	finally:
		cleanup()


def test_the_compose_of_what_is_run_by_hand_is_a_valid_file():
	"""Compose refused an address without a port, a container named by an id that is gone, and a word that looks like a number."""
	from compose_generator import ComposeGenerator
	_setup()
	core, _sent = _load()
	try:
		publish("1")
		image, label = f"{IMAGE}:latest", ["--label", "dcbtest=1"]
		for command in (["--name", f"{PREFIX}vpn", "-p", "127.0.0.1::80"],
						["--name", f"{PREFIX}app", "--network", f"container:{PREFIX}vpn", "--label", "commit=1234e56", "-e", "N=1e3",
							"--memory", "64m", "--memory-swap", "96m", "--cpu-quota", "50000"]):
			done = subprocess.run(["docker", "run", "-d", *label, *command, image], capture_output=True, text=True)
			assert done.returncode == 0, done.stderr
		for name, expected in (("vpn", "'127.0.0.1::80'"), ("app", f"container:{PREFIX}vpn")):
			document = core.generate_docker_compose(fetch(name))
			assert expected in document, document
			directory = tempfile.mkdtemp()
			with open(os.path.join(directory, "compose.yaml"), "w") as handle:
				handle.write(document)
			done = subprocess.run(["docker", "compose", "config"], cwd=directory, capture_output=True, text=True)
			assert done.returncode == 0, done.stderr + "\n" + document
		assert "1234e56" in done.stdout and "memswap_limit" in done.stdout and "cpus: 0.5" in done.stdout, done.stdout
	finally:
		cleanup()


def _versioned(version):
	return (f'LABEL org.opencontainers.image.version="{version}" '
			f'org.opencontainers.image.source="https://github.com/dgongut/docker-controller-bot"')


def test_an_update_says_which_version_it_goes_from_and_to():
	"""
	The check, the comparison before confirming, and the summary after: all
	three by the number the image declares, read from what was pulled anyway.
	"""
	_setup()
	core, sent = _load()
	try:
		core.store.set("bot.extended_messages", False)
		publish("1", _versioned("1.4.2"))
		container = run("versioned")
		ref = _ref(core, container)
		publish("2", _versioned("2.0.0"))

		core.manager_for(ref).force_check_update(core.ref_id(ref))
		assert core.store.update_versions(core.ref_host(ref), container.name) == ("1.4.2", "2.0.0")
		announced = [m for m in sent if m and core.get_text("available_update") in m]
		assert announced and "1.4.2 → <b>2.0.0</b>" in announced[-1], sent

		comparison = core.get_image_comparison(ref, container.name)
		assert (comparison["current_version"], comparison["new_version"]) == ("1.4.2", "2.0.0"), comparison
		body = core.comparison_body(comparison)
		assert core.get_text("update_major_short") in body, body
		assert comparison["new_age_days"] is not None and comparison["new_created_at"] > time.time() - 86400, comparison
		assert comparison["release_notes_url"].startswith("https://github.com/dgongut/docker-controller-bot/releases")

		assert "1.4.2" in core.available_updates_text([(ref, container.name)])

		sent.clear()
		core.update_container(ref, container.name)
		assert sent[-1] == (core.get_text("updated_one") + f"\n<table>\n<tr><td>{_opens(core, container.name)}</td>"
							"<td>1.4.2 → <b>2.0.0</b></td></tr>\n</table>"), sent[-1]
	finally:
		cleanup()


def test_with_extended_messages_the_result_says_the_versions_too():
	_setup()
	core, sent = _load()
	try:
		core.store.set("bot.extended_messages", True)
		publish("1", _versioned("3.1"))
		container = run("versioned-ext")
		publish("2", _versioned("3.2"))
		core.update_container(_ref(core, container), container.name)
		expected = core.update_result_text(core.host_registry.local_host_id(), container.name, "3.1", "3.2",
										   ref=_ref(core, client.containers.get(container.name)))
		assert expected in sent, sent
	finally:
		core.store.set("bot.extended_messages", False)
		cleanup()


def test_the_event_monitor_says_why_a_container_stopped_and_when_it_is_unhealthy():
	"""
	The monitor on the daemon's real event stream, while containers finish,
	fail, run out of memory, are stopped, and fail their healthcheck and
	recover. What it announces is what the user would read.
	"""
	_setup()
	core, _ = _load()
	monitor = core.DockerEventMonitor(core.host_registry.local_host_id())
	announced = []
	monitor._announce = lambda message, detail=None, **kw: announced.append((core.buttons.without_buttons(message), detail))
	reader = threading.Thread(target=monitor.detectar_eventos_contenedores, daemon=True)
	try:
		reader.start()
		deadline = time.time() + 10
		while not monitor.listening and time.time() < deadline:
			time.sleep(0.1)
		def go(name, command, **kwargs):
			return client.containers.run(BASE, command, name=PREFIX + name, detach=True, labels=LABEL, **kwargs)
		go("finishes", ["sh", "-c", "sleep 1; exit 0"])
		go("fails", ["sh", "-c", "echo 'ERROR: <sin base de datos>' >&2; sleep 1; exit 3"])
		# 8m was too little for runc itself on a loaded machine, and the
		# container never started.
		go("oom", ["sh", "-c", "sleep 1; tail /dev/zero"], mem_limit="32m", memswap_limit="32m")
		stopped = go("stopped", ["sleep", "300"])
		sick = go("sick", ["sh", "-c", "touch /ok; sleep 300"],
					healthcheck={"test": ["CMD", "test", "-f", "/ok"], "interval": 1_000_000_000, "retries": 2})
		time.sleep(4)
		stopped.stop(timeout=1)
		sick.exec_run(["rm", "/ok"])
		time.sleep(6)
		sick.exec_run(["touch", "/ok"])
		time.sleep(4)

		said = {}
		for message, detail in announced:
			for name in ("finishes", "fails", "oom", "stopped", "sick"):
				if f" {PREFIX}{name} " in _words(message):
					said.setdefault(name, []).append((message, detail))
		name = lambda n: PREFIX + n
		assert (core.get_text("container_finished", name("finishes")), None) in said["finishes"], said
		failed = [m for m in said["fails"] if m[0] == core.get_text("container_failed", name("fails"), "3")]
		assert failed and "ERROR: &lt;sin base de datos&gt;" in failed[0][1], said["fails"]
		# On a loaded machine Docker can lose the "oom" altogether, and then
		# it does not know either: State.OOMKilled comes from that event.
		if client.api.inspect_container(name("oom"))["State"]["OOMKilled"]:
			assert (core.get_text("container_oom", name("oom")), None) in said["oom"], said["oom"]
		else:
			# Its start is announced too: what is checked is how it ended.
			killed = core.get_text("container_failed", name("oom"), "137 (SIGKILL)")
			started = core.get_text("started_container", name("oom"))
			assert [m for m, _ in said["oom"] if m != started] == [killed], said["oom"]
		assert (core.get_text("stopped_container", name("stopped")), None) in said["stopped"], said["stopped"]
		health = [m for m, _ in said["sick"] if "sick" in m and "🟢" not in m]
		assert health == [core.get_text("container_unhealthy", name("sick")),
							core.get_text("container_healthy_again", name("sick"))], said["sick"]
	finally:
		monitor.stop()
		cleanup()


def test_a_version_label_left_on_the_container_by_4x_is_neither_read_nor_kept():
	"""
	Seen on a real host: 4.x copied every label of the image onto the
	containers it recreated. rosario-duckdns, on d860cc34-ls92, still carried
	org.opencontainers.image.version=c1012ade-ls54 from then, and the RC8
	summary said "c1012ade-ls54" on both sides of an update.
	"""
	_setup()
	core, sent = _load()
	try:
		core.store.set("bot.extended_messages", False)
		publish("1", 'LABEL org.opencontainers.image.version="d860cc34-ls91"')
		container = run("duck", labels={"org.opencontainers.image.version": "c1012ade-ls54"})
		assert core.running_version(core.host_registry.local_host_id(), container) == "d860cc34-ls91"
		publish("2", 'LABEL org.opencontainers.image.version="d860cc34-ls92"')
		core.update_container(_ref(core, container), container.name)
		# Long enough to go one under the other.
		assert sent[-1].endswith("<td>d860cc34-ls91<br>↓<br><b>d860cc34-ls92</b></td></tr>\n</table>"), sent[-1]
		labels = fetch("duck").attrs["Config"]["Labels"]
		assert labels.get("org.opencontainers.image.version") == "d860cc34-ls92", "la etiqueta vieja sigue pegada"
	finally:
		cleanup()


def test_info_tells_everything_about_a_real_container():
	"""
	/info against containers that have everything to show: a Compose service
	with a dependency and a dependent, a healthcheck, limits, ports, a named
	volume, a read-only bind and a tmpfs; and one stopped for running out of
	memory, privileged, on another's network.
	"""
	_setup()
	core, _ = _load()
	try:
		publish("1", 'LABEL org.opencontainers.image.version="1.4.2"')
		_compose_project(f"""
name: dcbtest
services:
  db: {{image: "{IMAGE}:latest", container_name: {PREFIX}db, labels: [dcbtest=1]}}
  plex:
    image: {IMAGE}:latest
    container_name: {PREFIX}plex
    labels: [dcbtest=1, DCB-Auto-Update]
    depends_on: [db]
    ports: ["25201:32400"]
    volumes: ["cfg:/config", "/tmp:/media:ro"]
    tmpfs: ["/transcode"]
    cpus: 2
    mem_limit: 256m
    healthcheck: {{test: ["CMD", "true"], interval: 1s}}
  overseerr: {{image: "{IMAGE}:latest", container_name: {PREFIX}overseerr, labels: [dcbtest=1], depends_on: [plex]}}
volumes:
  cfg: {{name: {PREFIX}cfg, labels: [dcbtest=1]}}
""")
		vpn = run("vpn")
		# 8m was too little for runc itself now and then, and the container
		# never started: "container init was OOM-killed".
		client.containers.run(BASE, ["sh", "-c", "sleep 1; tail /dev/zero"], name=PREFIX + "qb", detach=True,
								labels=LABEL, network_mode=f"container:{vpn.id}", mem_limit="32m", memswap_limit="32m",
								privileged=True)
		# Until Docker says it ran out of memory, not a fixed wait: OOMKilled
		# comes with an event of its own, and on a loaded runner it came after
		# the four seconds this used to give it, failing the test now and then.
		deadline = time.time() + 30
		while time.time() < deadline and not (fetch("qb").attrs.get("State") or {}).get("OOMKilled"):
			time.sleep(0.5)
		owner = core.manager(core.host_registry.local_host_id())
		# Each container it names opens its own.
		named = lambda shown, name: core.buttons.link(shown, f"open|{core.container_ref(owner.host_id, fetch(name))}")
		plex, _, can_start, gathered = owner.get_info(fetch("plex").id, PREFIX + "plex")
		assert not can_start
		# What it does with a new version is on its button now, not in the text.
		assert (gathered["update_mode"], gathered["update_mode_label"]) == ("auto", core.LABEL_AUTO_UPDATE), gathered
		for expected in ("💚", "<td>1.4.2</td>", f"({core.get_text('info_limit')}: 2 CPU)",
							"/ 256.0 MiB", "25201 → 32400/tcp", f"<td><code>{PREFIX}cfg</code></td><td><code>/config</code></td>",
							"<td><code>tmpfs</code></td><td><code>/transcode</code></td>", f"{core.get_text('info_depends_on')}: {named('db', 'db')}",
							f"{core.get_text('info_dependents')}: {named('overseerr', 'overseerr')}"):
			assert expected in plex, (expected, plex)
		qb, _, can_start, _ = owner.get_info(fetch("qb").id, PREFIX + "qb")
		assert can_start
		for expected in (core.get_text("info_oom"), "137 (SIGKILL)", named(f"{PREFIX}vpn", "vpn"),
							core.get_text("info_privileged"), f"<td>RAM</td><td>{core.get_text('info_limit')}: 32.0 MiB</td>"):
			assert expected in qb, (expected, qb)
		vpn_info, _, _, _ = owner.get_info(vpn.id, vpn.name)
		assert f"{core.get_text('info_network_shared_by')}: {named(f'{PREFIX}qb', 'qb')}" in vpn_info, vpn_info
	finally:
		cleanup()


def test_one_pass_updates_what_is_set_to_on_its_own_in_one_batch():
	"""
	What each container does with a new version, against a real daemon. Two
	update on their own —one set from the bot, one by its label—, one is left
	to say so and one is not checked, each on an image of its own with a new
	version published. One pass: the two go in a single batch with a single
	summary, before the message with buttons; the one to say so is announced
	and left as it was; the ignored one is left alone. And what was set from
	the bot outlives the update, which recreated the container.
	"""
	_setup()
	core, sent = _load()
	local = core.host_registry.local_host_id()
	names = ("auto", "label", "tell", "ignored")
	images = {name: f"{REGISTRY}/dcbtest/{name}" for name in names}
	original = core.DockerManager.list_containers
	# The pass looks at every container on the host: only these, here.
	core.DockerManager.list_containers = lambda self, *a, **k: [
		c for c in original(self, *a, **k) if c.name.startswith(PREFIX)]
	try:
		old = {}
		for name in names:
			old[name] = publish("1", image=images[name])
			labels = dict(LABEL, **({"DCB-Auto-Update": ""} if name == "label" else {}))
			client.containers.run(f"{images[name]}:latest", name=PREFIX + name, detach=True, labels=labels)
		assert core.set_update_mode(local, PREFIX + "auto", {}, f"{images['auto']}:latest", "auto") is None
		assert core.set_update_mode(local, PREFIX + "ignored", {}, f"{images['ignored']}:latest", "ignore") is None
		new = {name: publish("2", image=images[name]) for name in names}

		core.DockerUpdateMonitor()._check_fleet(cold_cache=False)

		assert (fetch("auto").image.id, fetch("label").image.id) == (new["auto"], new["label"]), sent
		assert (fetch("tell").image.id, fetch("ignored").image.id) == (old["tell"], old["ignored"]), sent
		assert all(fetch(name).status == "running" for name in names)
		summaries = [i for i, message in enumerate(sent) if core.get_text("updated_batch", 2, 2) in (message or "")]
		announces = [i for i, message in enumerate(sent) if core.get_text("available_updates", 1) in (message or "")]
		assert len(summaries) == 1 and len(announces) == 1 and summaries[0] < announces[0], sent
		assert PREFIX + "auto" in sent[summaries[0]] and PREFIX + "label" in sent[summaries[0]]
		assert core.store.container_update_mode(local, PREFIX + "auto") == "auto", "se perdió al recrearlo"
		assert [name for _, name in core.pending_updates()] == [PREFIX + "tell"]
	finally:
		core.DockerManager.list_containers = original
		core.store.forget_host_containers(local)
		cleanup()


def test_unraid_is_told_through_a_helper_that_never_starts():
	"""
	What unraid.py writes, written by Docker itself: a helper created and never
	started, the files read and written through the API `docker cp` uses.
	Unraid's directories are temporary ones here, and the host is taken for
	Unraid; the rest is as on a real one, image VOLUME included.
	"""
	import json
	import shutil

	import unraid

	_setup()
	status_dir, info_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
	saved = unraid.STATUS_DIR, unraid.INFO_DIR, unraid.is_unraid
	try:
		publish("1", "VOLUME /db")
		container = run("unraid", labels={unraid.MANAGED_LABEL: unraid.MANAGED_BY_UNRAID})
		key = f"{IMAGE}:latest"
		old = "sha256:" + "0" * 64
		other = {"local": old, "remote": old, "status": "true"}
		with open(os.path.join(status_dir, unraid.STATUS_FILE), "w") as f:
			json.dump({key: {"local": old, "remote": "sha256:" + "1" * 64, "status": "false"},
						"lscr.io/linuxserver/plex:latest": other}, f, indent=4)
		with open(os.path.join(info_dir, unraid.INFO_FILE), "w") as f:
			json.dump({container.name: {"updated": "false"}, "plex": {"updated": "true"}}, f, indent=4)
		volumes_before = {v.name for v in client.volumes.list()}

		unraid.STATUS_DIR, unraid.INFO_DIR = status_dir, info_dir
		unraid.is_unraid = lambda client: True
		logged = []
		unraid.sync_after_update(client, "h_local", fetch("unraid"), logged.append)

		digest = unraid.pulled_digest(client.images.get(container.image.id).attrs["RepoDigests"], key)
		assert digest, logged
		with open(os.path.join(status_dir, unraid.STATUS_FILE)) as f:
			status = json.load(f)
		assert status[key] == {"local": digest, "remote": digest, "status": "true"}, (status, logged)
		assert status["lscr.io/linuxserver/plex:latest"] == other
		with open(os.path.join(info_dir, unraid.INFO_FILE)) as f:
			assert json.load(f) == {"plex": {"updated": "true"}}, logged
		assert not [c.name for c in client.containers.list(all=True) if c.name.startswith(unraid.HELPER_PREFIX)]
		# The image's VOLUME got a tmpfs, not an anonymous volume left behind.
		assert {v.name for v in client.volumes.list()} == volumes_before
		events = client.events(since=int(time.time()) - 60, until=int(time.time()) + 1, decode=True,
								filters={"type": "container", "label": f"{unraid.HELPER_LABEL}={unraid.HELPER_KIND}"})
		actions = {event.get("Action") for event in events}
		assert "create" in actions and "destroy" in actions and "start" not in actions, actions
	finally:
		unraid.STATUS_DIR, unraid.INFO_DIR, unraid.is_unraid = saved
		shutil.rmtree(status_dir, ignore_errors=True)
		shutil.rmtree(info_dir, ignore_errors=True)
		cleanup()


def test_a_restart_from_the_bot_is_told_once_with_the_real_events():
	"""
	The monitor on the daemon's event stream while the bot restarts one
	container, another fails to come back, and a third is restarted by
	somebody else, which is still a stop and a start.
	"""
	_setup()
	core, _ = _load()
	host = core.host_registry.local_host_id()
	monitor = core.DockerEventMonitor(host)
	told = []
	original = core.send_message, core.send_message_to_notification_channel
	core.send_message = core.send_message_to_notification_channel = lambda chat_id=None, message=None, **kw: told.append(core.buttons.without_buttons(message))
	reader = threading.Thread(target=monitor.detectar_eventos_contenedores, daemon=True)
	on_the_host = lambda command: client.containers.run(BASE, command, remove=True, volumes={"/tmp": {"bind": "/host", "mode": "rw"}})
	folder = f"{PREFIX}goes-away"
	forever = ["sh", "-c", "trap 'exit 0' TERM; sleep 300 & wait"]
	try:
		on_the_host(["mkdir", "-p", f"/host/{folder}"])
		fine, others = (client.containers.run(BASE, forever, name=PREFIX + name, detach=True, labels=LABEL) for name in ("fine", "others"))
		broken = client.containers.run(BASE, forever, name=f"{PREFIX}broken", detach=True, labels=LABEL,
										mounts=[docker.types.Mount("/data", f"/tmp/{folder}", type="bind")])
		on_the_host(["rmdir", f"/host/{folder}"])
		reader.start()
		deadline = time.time() + 10
		while not monitor.listening and time.time() < deadline:
			time.sleep(0.1)
		manager = core.manager(host)
		assert manager.restart_container(fine.short_id, fine.name) is None
		assert manager.restart_container(broken.short_id, broken.name).startswith(core.get_text("error_restarting_container", broken.name))
		others.restart(timeout=5)
		time.sleep(2)
		said = lambda container: [message for message in told if f" {container.name} " in _words(message)]
		assert said(fine) == [core.get_text("restarted_container", fine.name)], told
		assert said(broken) == [core.get_text("stopped_container", broken.name)], told
		assert said(others) == [core.get_text("stopped_container", others.name), core.get_text("started_container", others.name)], told
	finally:
		monitor.stop()
		core.send_message, core.send_message_to_notification_channel = original
		cleanup()


def test_starting_a_paused_container_resumes_it():
	"""Docker answers 409 to a start, and the container stayed paused with no way out from the bot."""
	_setup()
	core, sent = _load()
	try:
		container = client.containers.run(BASE, ["sleep", "300"], name=f"{PREFIX}paused", detach=True, labels=LABEL)
		container.pause()
		owner = core.manager(core.host_registry.local_host_id())
		assert owner.start_container(container.short_id, container.name) is None
		container.reload()
		assert container.status == "running", container.status
		assert sent == [core.get_text("resumed_container", _opens(core, container.name))], sent
	finally:
		cleanup()


def test_what_was_just_stopped_is_not_listed_as_running():
	"""
	Docker 23 to 27 answer a stop before their list has it: read right away, as
	the menu of /stop is painted again, it said running every time.
	"""
	_setup()
	from docker_update import stop_container
	import container_listing
	try:
		for number in range(5):
			container = client.containers.run(BASE, ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"],
											  name=f"{PREFIX}listed-{number}", detach=True, labels=LABEL)
			stop_container(container)
			listed = {c.name: c.status for c in container_listing.list_containers(client, all=True)}
			assert listed[container.name] == "exited", listed
	finally:
		cleanup()


def test_the_monitor_hears_through_its_filter_what_it_reads():
	"""
	The event stream asks the daemon only for MONITORED_EVENTS. A filter that
	left one out would be silence nothing complains about, so this runs the
	monitor itself against the daemon: every action it reads has to arrive,
	healthchecks included, and none of their exec events. And the level comes
	from the label inside each event: a container that only notifies problems
	says it is unhealthy but not that it started or was stopped, and one that
	notifies nothing says nothing, not even that it ran out of memory.
	"""
	core, _sent = _load()
	host_registry = core.host_registry
	saved_hosts = core.store.get("hosts")
	core.store.set("hosts", [{"id": "h_local", "alias": "test", "local": True,
							   "url": os.environ.get("DOCKER_HOST") or host_registry.LOCAL_SOCKET_URL}])
	host_registry.reset()
	monitor = core.DockerEventMonitor("h_local")
	announced, received = [], []
	monitor._announce = lambda message, detail=None, **kw: announced.append(core.buttons.without_buttons(message))
	handle = monitor._handle_event
	monitor._handle_event = lambda event: received.append(event.get("Action", "")) or handle(event)
	thread = threading.Thread(target=monitor.detectar_eventos_contenedores, daemon=True)
	thread.start()
	time.sleep(1)
	try:
		plain = client.containers.run(BASE, ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"],
									  name=f"{PREFIX}ev-plain", detach=True, labels=LABEL)
		problems = client.containers.run(
			BASE, ["sh", "-c", "touch /ok; sleep 4; rm /ok; trap 'exit 0' TERM; sleep 3600 & wait"],
			name=f"{PREFIX}ev-problems", detach=True, labels=dict(LABEL, **{"DCB-Notifications": "problems"}),
			healthcheck={"test": ["CMD-SHELL", "test -f /ok"], "interval": 1_000_000_000, "retries": 1})
		# 32m and not 8m, which was too little for runc itself now and then.
		# Filled by `tail`, which reads /dev/zero as one endless line, and
		# again and again: what is killed is `tail`, and the shell goes on.
		# When running out of memory ended the container Docker could lose
		# the oom, busy as it was with the end, and there was no other to
		# wait for.
		quiet = client.containers.run(BASE, ["sh", "-c", "while :; do sleep 1; tail /dev/zero; done"],
									  name=f"{PREFIX}ev-quiet", detach=True, mem_limit="32m", memswap_limit="32m",
									  labels=dict(LABEL, **{"DCB-Notifications": "none"}))
		# Until both have happened, not a fixed time: the oom as well, which
		# comes as an event of its own whenever the kernel gets to it.
		deadline = time.time() + 30
		while time.time() < deadline and (core.get_text("container_unhealthy", problems.name) not in announced
										  or "oom" not in received):
			time.sleep(0.5)
		plain.stop(timeout=5)
		problems.stop(timeout=5)
		quiet.kill()
		time.sleep(3)
	finally:
		monitor.stop()
		thread.join(10)
		cleanup()
		core.store.set("hosts", saved_hosts)
		host_registry.reset()

	actions = {action.split(":")[0] for action in received}
	assert actions <= set(core.MONITORED_EVENTS), actions
	assert {"create", "start", "kill", "die", "oom", "health_status"} <= actions, actions
	assert not [a for a in received if a.startswith("exec_")], received
	assert core.get_text("started_container", plain.name) in announced, announced
	assert core.get_text("stopped_container", plain.name) in announced, announced
	assert core.get_text("container_unhealthy", problems.name) in announced, announced
	assert not [m for m in announced if problems.name in m and m != core.get_text("container_unhealthy", problems.name)], announced
	assert not [m for m in announced if quiet.name in m], announced


def test_a_prune_deletes_what_it_said_it_would():
	"""
	There is no dry run to ask: what is unused is worked out, and it is only
	worth saying if it is what Docker then deletes. On the versions the bot
	meets, which do not agree: 28 lists as unused a network in use, and before
	23 the volumes with a name went too.

	Only on a Docker that is thrown away, and says so: it prunes all of it, and
	not just what these tests made.
	"""
	if os.environ.get("DCB_THROWAWAY_DOCKER") != "1":
		print("     (sin DCB_THROWAWAY_DOCKER=1 no se limpia ningún Docker: no comprobado)")
		return
	_setup()
	core, _sent = _load()
	owner = core.manager(core.host_registry.local_host_id())
	api, labels = client.api, LABEL
	name = lambda what: f"{PREFIX}prune-{what}"
	client.images.pull(BASE)
	client.images.get(BASE).tag("dcbtest-prune", "sin-usar")
	client.containers.run(BASE, ["sleep", "300"], name=name("viva"), detach=True, labels=labels)
	client.containers.create(BASE, name=name("creada"), labels=labels)
	paused = client.containers.run(BASE, ["sleep", "300"], name=name("pausada"), detach=True, labels=labels)
	paused.pause()
	for network in ("libre", "usada", "parada"):
		client.networks.create(name(network), labels=labels)
	client.networks.get(name("usada")).connect(name("viva"))
	done = subprocess.run(["docker", "network", "create", "--config-only", "--label", "dcbtest=1", name("plantilla")], capture_output=True, text=True)
	assert done.returncode == 0, done.stderr
	client.networks.get(name("parada")).connect(name("creada"))
	client.volumes.create(name("con-nombre"), labels=labels)
	client.containers.create(BASE, name=name("anonimo"), volumes=["/datos"], labels=labels).remove()
	# As an NFS share would be: with a name, and without one.
	options = {"type": "tmpfs", "device": "tmpfs", "o": "size=1m"}
	client.volumes.create(name("con-opciones"), driver_opts=options, labels=labels)
	client.containers.create(BASE, name=name("opciones"), labels=labels, mounts=[docker.types.Mount(
		"/datos", None, type="volume", driver_config=docker.types.DriverConfig("local", options))]).remove()
	try:
		names = lambda: {entry["Names"][0].lstrip("/") for entry in api.containers(all=True)}
		networks = lambda: {network["Name"] for network in api.networks()}
		volumes = lambda: {volume["Name"] for volume in (api.volumes() or {}).get("Volumes") or []}
		images = lambda: {image["Id"] for image in api.images()}
		for kind, there in (("volumes", volumes), ("networks", networks), ("images", images), ("containers", names)):
			said, before = owner.prune_preview(kind), there()
			assert said is not None, kind
			message, _details, _cleaned = getattr(owner, f"prune_{kind}")()
			gone = before - there()
			assert len(gone) == said.count, (kind, said, gone, message)
			if kind in ("networks", "containers") or said.names and kind == "volumes":
				assert gone == set(said.names), (kind, said, gone)
		assert (name("con-nombre") in volumes()) != _before_api("1.42")
		assert name("con-opciones") in volumes() and name("usada") in networks() and {name("viva"), name("pausada")} <= names()
		# Before 23 it takes reading the whole disk, and is not told.
		assert (owner.prune_preview("builds") is None) == _before_api("1.42")
	finally:
		cleanup()


def test_zz_the_registry_goes_when_the_tests_are_done():
	"""Last by name, so the registry is there for all the others."""
	cleanup()
	try:
		client.containers.get(REGISTRY_NAME).remove(force=True, v=True)
	except docker.errors.NotFound:
		pass
