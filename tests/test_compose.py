"""
The docker-compose /compose writes from a container's configuration.

Against a real Docker, test_real_docker brings a container up again from it.
Here, what each part of the configuration is written as: the document is read
back as compose would, and each expectation is what its reference says.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

if harness.SRC not in sys.path:
	sys.path.insert(0, harness.SRC)

import yaml

from compose_generator import ComposeGenerator


def _written(**config):
	"""The service written from a configuration, and the whole document."""
	document = yaml.safe_load(ComposeGenerator("web", {"image": "nginx:1.27", **config}).to_yaml())
	return document["services"]["web"], document


def test_ports_say_the_address_they_are_published_on():
	service, _document = _written(ports={
		"80/tcp": [{"HostIp": "", "HostPort": "8080"}, {"HostIp": "::", "HostPort": "8080"}],
		"81/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8081"}, {"HostIp": "127.0.0.1", "HostPort": ""}],
		# In brackets, or where the address ends cannot be told.
		"82/tcp": [{"HostIp": "::1", "HostPort": "8082"}, {"HostIp": "fd00::5", "HostPort": ""}],
		"53/udp": [{"HostIp": "0.0.0.0", "HostPort": "53"}],
		"99/tcp": None})
	assert service["ports"] == ["8080:80", "127.0.0.1:8081:81", "127.0.0.1::81", "[::1]:8082:82", "[fd00::5]::82", "53:53/udp"], service["ports"]


def test_volumes_keep_how_they_are_mounted():
	service, document = _written(
		volumes=["datos:/data:ro", "/srv/media:/media:rw,z"],
		mounts_list=[
			{"Type": "volume", "Source": "datos", "Target": "/data"},
			{"Type": "bind", "Source": "/m", "Target": "/m", "ReadOnly": True, "BindOptions": {"Propagation": "rshared"}},
			{"Type": "bind", "Source": "/n", "Target": "/n", "BindOptions": {"Propagation": "rprivate"}},
			{"Type": "volume", "Source": "otro", "Target": "/otro"},
			{"Type": "tmpfs", "Target": "/cache", "TmpfsOptions": {"SizeBytes": 1048576, "Mode": 0o1777}},
			{"Type": "tmpfs", "Target": "/vacio"}],
		anonymous_targets=["/anonimo", "/data"], tmpfs_mounts={"/run": "size=64m", "/tmp": ""})
	assert service["volumes"] == ["datos:/data:ro", "/srv/media:/media:rw,z", "/m:/m:ro,rshared", "/n:/n", "otro:/otro", "/anonimo"], service["volumes"]
	assert service["tmpfs"] == ["/run:size=64m", "/tmp", "/cache:size=1048576,mode=1777", "/vacio"], service["tmpfs"]
	assert set(document["volumes"]) == {"datos", "otro"}, document["volumes"]


def test_part_of_a_volume_and_an_image_are_not_a_whole_volume():
	"""In the short syntax there is no place for it: all of the volume was mounted, and one called as the image."""
	service, document = _written(mounts_list=[
		{"Type": "volume", "Source": "datos", "Target": "/data", "ReadOnly": True, "VolumeOptions": {"Subpath": "web/html", "NoCopy": True}},
		{"Type": "volume", "Source": "otro", "Target": "/otro", "VolumeOptions": {}},
		{"Type": "image", "Source": "alpine:3", "Target": "/img", "ImageOptions": {"Subpath": "etc"}},
		{"Type": "image", "Source": "busybox", "Target": "/bin2"}])
	assert service["volumes"] == [
		{"type": "volume", "source": "datos", "target": "/data", "read_only": True, "volume": {"subpath": "web/html", "nocopy": True}},
		"otro:/otro",
		{"type": "image", "source": "alpine:3", "target": "/img", "image": {"subpath": "etc"}},
		{"type": "image", "source": "busybox", "target": "/bin2"}], service["volumes"]
	assert set(document["volumes"]) == {"datos", "otro"}, document["volumes"]


def test_what_compose_would_expand_or_misread_is_written_so_that_it_does_not():
	service, _document = _written(
		environment=["PRECIO=$5", "CASA=$HOME", "NOTA=x: y # z", "VACIA="], labels={"traefik.enable": "true", "n": "1"},
		command=["sh", "-c", "echo \"hola\" && exec sleep $T"], user="1000", hostname="0123")
	assert service["environment"] == ["PRECIO=$$5", "CASA=$$HOME", "NOTA=x: y # z", "VACIA="], service["environment"]
	assert service["labels"] == {"traefik.enable": "true", "n": "1"} and service["command"][2] == "echo \"hola\" && exec sleep $$T"
	assert service["user"] == "1000" and service["hostname"] == "0123", "ni números ni en octal"


def test_limits_devices_and_gpus_are_under_their_names_in_compose():
	service, _document = _written(
		ulimits=[{"Name": "nofile", "Soft": 1024, "Hard": 2048}, {"Name": "nproc", "Soft": 5, "Hard": 5}, {"Soft": 1}],
		devices=["/dev/dri:/dev/dri:rwm"], blkio_weight=300, blkio_weight_device=[{"Path": "/dev/sda", "Weight": 200}],
		device_read_bps=[{"Path": "/dev/sda", "Rate": 1048576}, {}],
		host_config_extra={"Annotations": {"a": "b"}, "DeviceRequests": [
			{"Driver": "nvidia", "Count": -1, "DeviceIDs": None, "Capabilities": [["gpu", "video"]], "Options": {}},
			{"Driver": "", "Count": 0, "DeviceIDs": ["0", "1"], "Capabilities": [["gpu"]], "Options": {"virtualization": "false"}},
			{"Count": 2, "Capabilities": [["gpu"]]}]})
	assert service["ulimits"] == {"nofile": {"soft": 1024, "hard": 2048}, "nproc": 5}, service["ulimits"]
	assert service["blkio_config"] == {"weight": 300, "weight_device": [{"path": "/dev/sda", "weight": 200}],
										"device_read_bps": [{"path": "/dev/sda", "rate": 1048576}]}, service["blkio_config"]
	assert service["devices"] == ["/dev/dri:/dev/dri:rwm"] and service["annotations"] == {"a": "b"}
	assert service["deploy"]["resources"]["reservations"]["devices"] == [
		{"driver": "nvidia", "count": "all", "capabilities": ["gpu", "video"]},
		{"device_ids": ["0", "1"], "capabilities": ["gpu"], "options": {"virtualization": "false"}},
		{"count": 2, "capabilities": ["gpu"]}], service["deploy"]


def test_only_what_is_not_the_default_is_written():
	service, document = _written(
		ipc_mode="private", runtime="runc", cgroupns="private", restart_policy={"Name": "no"}, privileged=False,
		log_config={"Type": "json-file", "Config": {}}, network_mode="default")
	assert set(service) == {"image", "container_name"}, service
	assert set(document) == {"services"}, document


def test_a_healthcheck_is_in_seconds_and_one_switched_off_stays_off():
	service, _document = _written(healthcheck={"Test": ["CMD-SHELL", "curl -f localhost || exit 1"], "Interval": 30 * 10 ** 9,
												"Timeout": 1500 * 10 ** 6, "StartPeriod": 90 * 10 ** 9, "Retries": 3})
	assert service["healthcheck"] == {"test": ["CMD-SHELL", "curl -f localhost || exit 1"], "interval": "30s", "timeout": "1500ms",
										"start_period": "1m30s", "retries": 3}, service["healthcheck"]
	service, _document = _written(healthcheck={"Test": ["NONE"]})
	assert service["healthcheck"] == {"disable": True}, service
