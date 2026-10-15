#
# foris-controller
# Copyright (C) 2020-2023 CZ.NIC, z.s.p.o. (http://www.nic.cz/)
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation,
# Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301  USA
#

import logging
from enum import Enum

from foris_controller.exceptions import GenericError, UciException
from foris_controller.utils import parse_to_list, unwrap_list
from foris_controller_backends.cmdline import AsyncCommand, BaseCmdLine
from foris_controller_backends.files import BaseFile
from foris_controller_backends.maintain import MaintainCommands
from foris_controller_backends.uci import (
    UciBackend,
    get_option_named,
    get_sections_by_type,
    parse_bool,
    section_exists,
    store_bool,
)

logger = logging.getLogger(__name__)

# --- 802.1Q VLAN helpers (used by the wan, lan, guest and networks backends) ---
#
# VLANs are stored in /etc/config/network as explicit `device` sections of type '8021q'
# (named `vlan_<iface>_<vid>`). Bridges (lan, guest) get the VLAN devices as additional ports;
# wan uses the "default" VLAN as its device and every other WAN VLAN gets an unconfigured
# interface (`wan_<iface>_<vid>`, proto 'none').

VLAN_SECTION_PREFIX = "vlan_"
WAN_VLAN_IFACE_PREFIX = "wan_"


def _safe_name(iface: str) -> str:
    return iface.replace("-", "_").replace(".", "_")


def vlan_device_name(iface: str, vid: int) -> str:
    return f"{iface}.{vid}"


def vlan_section_name(iface: str, vid: int) -> str:
    return f"{VLAN_SECTION_PREFIX}{_safe_name(iface)}_{vid}"


def wan_vlan_iface_name(iface: str, vid: int) -> str:
    return f"{WAN_VLAN_IFACE_PREFIX}{_safe_name(iface)}_{vid}"


def parse_vlan_device(network_data: dict, name: str) -> tuple[str, int | None]:
    """Split device name to the base interface and VLAN ID.

    Explicit 8021q device sections are checked first, plain `<iface>.<vid>` names
    (implicit VLANs created by netifd) are supported as a fallback.

    :returns: (base interface, vlan id or None when the device is not a VLAN)
    """
    for section in get_sections_by_type(network_data, "network", "device"):
        data = section["data"]
        if data.get("type") == "8021q" and data.get("name") == name and "ifname" in data and "vid" in data:
            try:
                return data["ifname"], int(data["vid"])
            except ValueError:
                break
    base, sep, vid = name.rpartition(".")
    if sep and base and vid.isdigit():
        return base, int(vid)
    return name, None


def _bridge_section(network_data: dict, net: str) -> str | None:
    """Find name of the bridge device section of the network (`lan`, `guest`)."""
    from foris_controller_backends.networks import convert_network_name

    net = convert_network_name(net)
    if section_exists(network_data, "network", f"br_{net}"):
        return f"br_{net}"
    # anonymous bridge, e.g. `br-lan` or `br-guest-turris`
    names = {f"br-{net}", f"br-{net.replace('_', '-')}"}
    for section in get_sections_by_type(network_data, "network", "device"):
        if section["data"].get("name") in names and section["data"].get("type", "bridge") == "bridge":
            return section["name"]
    return None


def _bridge_ports(network_data: dict, section: str | None) -> list[str]:
    if section is None:
        return []
    ports = get_option_named(network_data, "network", section, "ports", [])
    return list(ports) if isinstance(ports, (list, tuple)) else [ports]


def _get_bridge_vlans(network_data: dict, net: str) -> list[dict]:
    """Get VLANs which are added to the bridge of the network as additional ports."""
    result = []
    for port in _bridge_ports(network_data, _bridge_section(network_data, net)):
        base, vid = parse_vlan_device(network_data, port)
        if vid is not None:
            result.append({"interface": base, "vlan_id": vid})
    return result


def _get_wan_vlans(network_data: dict) -> list[dict]:
    """Get wan VLANs. The first record is the default one (the one used by the `wan` interface).

    Empty list is returned when wan device is not configured.
    """
    wan_device = get_option_named(network_data, "network", "wan", "device", "")
    if not wan_device or wan_device.startswith("@"):
        return []
    base, vid = parse_vlan_device(network_data, wan_device)
    default = {"interface": base, "default": True}
    if vid is not None:
        default["vlan_id"] = vid
    result = [default]

    extras = []
    for section in get_sections_by_type(network_data, "network", "interface"):
        if not section["name"].startswith(WAN_VLAN_IFACE_PREFIX):
            continue
        extra_base, extra_vid = parse_vlan_device(network_data, section["data"].get("device", ""))
        if extra_vid is None or section["name"] != wan_vlan_iface_name(extra_base, extra_vid):
            continue  # not created by us
        extras.append({"interface": extra_base, "vlan_id": extra_vid})
    result.extend(sorted(extras, key=lambda e: (e["interface"], e["vlan_id"])))
    return result


def get_vlans(network_data: dict, network: str) -> list[dict]:
    """Get VLANs of the network (`wan`, `lan` or `guest`).

    wan: the first record is the default VLAN, the rest are additional ones (see `_get_wan_vlans`).
    lan, guest: VLANs added to the bridge of the network as additional ports.
    """
    if network == "wan":
        return _get_wan_vlans(network_data)
    return _get_bridge_vlans(network_data, network)


def available_interfaces(net: str) -> list[str]:
    """Get ethernet ports assigned (untagged) to the network (`wan`, `lan`, `guest`) by the networks module.

    Note: don't call it inside of an open `UciBackend` transaction, the networks module opens its own.
    """
    from foris_controller_backends.networks import NetworksUci

    return [e["id"] for e in NetworksUci().get_settings()["networks"][net] if e["type"] == "eth"]


def validate_vlans(
    vlans: list[dict],
    available: list[str],
) -> list[dict]:
    """Check the parts of the requested vlans which can't be checked by the json schema.

    The structure (tagged VLANs, exactly one default VLAN of wan, ...) is checked by the json schema.

    :param available: interfaces which can be used
    :returns: list of reasons, empty if the vlans are valid
    """
    reasons = []
    seen = set()
    for vlan in vlans:
        iface, vid = vlan["interface"], vlan.get("vlan_id")
        reason = {"interface": iface}
        if vid is not None:
            reason["vlan_id"] = vid
        if iface not in available:
            reasons.append({"msg": "interface-not-available", **reason})
        elif (iface, vid) in seen:  # e.g. the default and the additional VLAN of wan
            reasons.append({"msg": "vlan-duplicate", **reason})
        seen.add((iface, vid))
    return reasons


def _find_vlan_section(network_data: dict, name: str) -> str | None:
    """Find the 8021q device section of the device (e.g. `lan1.20`) whatever its section name is.

    The section might have been created by the user (e.g. in LuCI), duplicated sections must be avoided.
    """
    for section in get_sections_by_type(network_data, "network", "device"):
        if section["data"].get("type") == "8021q" and section["data"].get("name") == name:
            return section["name"]
    return None


def ensure_vlan_device(backend: UciBackend, iface: str, vid: int) -> str:
    """Create (or update) the 8021q device section.

    :returns: name of the vlan device, e.g. `lan1.20`
    """
    name = vlan_device_name(iface, vid)
    section = _find_vlan_section(backend.read("network"), name) or vlan_section_name(iface, vid)
    backend.add_section("network", "device", section)
    backend.set_option("network", section, "type", "8021q")
    backend.set_option("network", section, "ifname", iface)
    backend.set_option("network", section, "vid", vid)
    backend.set_option("network", section, "name", name)
    return name


def _is_referenced(network_data: dict, device: str) -> bool:
    for section in get_sections_by_type(network_data, "network", "interface"):
        if section["data"].get("device") == device:
            return True
    for section in get_sections_by_type(network_data, "network", "device"):
        ports = section["data"].get("ports", [])
        if device in (ports if isinstance(ports, (list, tuple)) else [ports]):
            return True
    return False


def remove_vlan_device(backend: UciBackend, device: str) -> None:
    """Delete the 8021q device section created by us, but only if nothing references the device anymore."""
    network_data = backend.read("network")
    if _is_referenced(network_data, device):
        return
    for section in get_sections_by_type(network_data, "network", "device"):
        data = section["data"]
        if (
            section["name"].startswith(VLAN_SECTION_PREFIX)
            and data.get("type") == "8021q"
            and data.get("name") == device
        ):
            backend.del_section("network", section["name"])


def set_bridge_vlans(backend: UciBackend, net: str, vlans: list[dict]) -> bool:
    """Replace VLAN ports of the bridge, untagged ports are kept untouched.

    :param net: `lan` or `guest`
    :returns: False if the bridge doesn't exist
    """
    network_data = backend.read("network")
    section = _bridge_section(network_data, net)
    if section is None:
        logger.error("Bridge of network '%s' not found, can't set VLANs.", net)
        return False

    untagged, old_vlan_devices = [], []
    for port in _bridge_ports(network_data, section):
        if parse_vlan_device(network_data, port)[1] is None:
            untagged.append(port)
        else:
            old_vlan_devices.append(port)

    new_vlan_devices = [ensure_vlan_device(backend, e["interface"], e["vlan_id"]) for e in vlans]
    ports = untagged + new_vlan_devices
    backend.replace_list("network", section, "ports", ports)

    for device in old_vlan_devices:
        if device not in new_vlan_devices:
            remove_vlan_device(backend, device)
    return True


def update_sqm_wan_interface(backend: UciBackend, device: str | None) -> None:
    """Keep the existing sqm record of wan bound to the device that actually carries the traffic.

    Nothing is done when there is no device or when sqm is not configured (it might not be installed).
    """
    if not device:
        return
    try:
        if section_exists(backend.read("sqm"), "sqm", WanUci._LNAME):
            backend.set_option("sqm", WanUci._LNAME, "interface", device)
    except UciException:
        logger.error("Unable to update sqm interface for WAN")


def remove_from_firewall_zones(backend: UciBackend, network: str) -> None:
    """Remove the (deleted) network from networks of all firewall zones."""
    try:
        firewall_data = backend.read("firewall")
    except UciException:
        return  # firewall is not configured
    for zone in get_sections_by_type(firewall_data, "firewall", "zone"):
        networks = zone["data"].get("network", [])
        networks = list(networks) if isinstance(networks, (list, tuple)) else networks.split()
        if network in networks:
            backend.replace_list("firewall", zone["name"], "network", [e for e in networks if e != network])


def set_wan_vlans(backend: UciBackend, vlans: list[dict], old_vlans: list[dict] | None = None) -> str | None:
    """Set wan VLANs.

    The default VLAN is used by the `wan` interface (untagged when it has no vlan_id). Other VLANs
    are created as unconfigured interfaces so they can be configured by the user.
    When there is no default VLAN in `vlans` (e.g. wan has no port assigned) all wan VLANs are removed.

    :param old_vlans: previous wan VLANs, if they can't be determined from the current uci data
                      (e.g. wan device was already overwritten in the same transaction)
    :returns: device used by the `wan` interface (e.g. `eth2` or `eth2.848`), None if there is no default VLAN
    """
    network_data = backend.read("network")
    if old_vlans is None:
        old_vlans = get_vlans(network_data, "wan")

    default = next((e for e in vlans if e.get("default")), None)
    wan_device = None
    new_extras = []
    if default:
        base = default["interface"]
        wan_device = ensure_vlan_device(backend, base, default["vlan_id"]) if "vlan_id" in default else base
        backend.set_option("network", "wan", "device", wan_device)
        # the device section describes the physical port (custom mac is set there)
        backend.add_section("network", "device", "dev_wan")
        backend.set_option("network", "dev_wan", "name", base)

        new_extras = [e for e in vlans if not e.get("default")]
        for extra in new_extras:
            device = ensure_vlan_device(backend, extra["interface"], extra["vlan_id"])
            iface = wan_vlan_iface_name(extra["interface"], extra["vlan_id"])
            if not section_exists(network_data, "network", iface):
                backend.add_section("network", "interface", iface)
                backend.set_option("network", iface, "proto", "none")
                backend.set_option("network", iface, "device", device)

    # clean up what is not used anymore
    new_keys = {(e["interface"], e["vlan_id"]) for e in new_extras}
    for old in old_vlans[1:]:
        if (old["interface"], old["vlan_id"]) not in new_keys:
            iface = wan_vlan_iface_name(old["interface"], old["vlan_id"])
            backend.del_section("network", iface)
            remove_from_firewall_zones(backend, iface)
            remove_vlan_device(backend, vlan_device_name(old["interface"], old["vlan_id"]))
    old_default = old_vlans[0] if old_vlans else None
    if old_default and "vlan_id" in old_default:
        old_device = vlan_device_name(old_default["interface"], old_default["vlan_id"])
        if old_device != wan_device:
            remove_vlan_device(backend, old_device)

    return wan_device


class WanUci:
    _LNAME = "wan_limit_turris"

    def get_settings(self):
        with UciBackend() as backend:
            network_data = backend.read("network")
            sqm_data = backend.read("sqm")
            try:
                wireless_data = backend.read("wireless")
            except UciException:
                wireless_data = {}

        # WAN
        wan_settings = {}
        wan_settings["wan_type"] = get_option_named(network_data, "network", "wan", "proto")
        if wan_settings["wan_type"] == "dhcp":
            hostname = get_option_named(network_data, "network", "wan", "hostname", "")
            wan_settings["wan_dhcp"] = {"hostname": hostname} if hostname else {}
        elif wan_settings["wan_type"] == "static":
            wan_settings["wan_static"] = {
                "ip": get_option_named(network_data, "network", "wan", "ipaddr"),
                "netmask": get_option_named(network_data, "network", "wan", "netmask"),
                "gateway": get_option_named(network_data, "network", "wan", "gateway"),
            }
            dns = get_option_named(network_data, "network", "wan", "dns", [])
            dns = dns if isinstance(dns, (list, tuple)) else [e for e in dns.split(" ") if e]
            dns = reversed(dns)  # dns with higher priority should be added last
            wan_settings["wan_static"].update(zip(("dns1", "dns2"), dns))
        elif wan_settings["wan_type"] == "pppoe":
            wan_settings["wan_pppoe"] = {
                "username": get_option_named(network_data, "network", "wan", "username", ""),
                "password": get_option_named(network_data, "network", "wan", "password", ""),
            }

        # WAN6
        wan6_settings = {}
        wan6_settings["wan6_type"] = get_option_named(network_data, "network", "wan6", "proto", "dhcpv6")
        if wan6_settings["wan6_type"] == "static":
            wan6_settings["wan6_static"] = {
                "ip": get_option_named(network_data, "network", "wan6", "ip6addr", ""),
                "network": unwrap_list(get_option_named(network_data, "network", "wan6", "ip6prefix", "")),
                "gateway": get_option_named(network_data, "network", "wan6", "ip6gw", ""),
            }
            dns = get_option_named(network_data, "network", "wan6", "dns", [])
            dns = dns if isinstance(dns, (list, tuple)) else [e for e in dns.split(" ") if e]
            dns = reversed(dns)  # dns with higher priority should be last
            wan6_settings["wan6_static"].update(zip(("dns1", "dns2"), dns))
        elif wan6_settings["wan6_type"] == "dhcpv6":
            wan6_settings["wan6_dhcpv6"] = {"duid": get_option_named(network_data, "network", "wan6", "clientid", "")}
        elif wan6_settings["wan6_type"] == "6to4":
            wan6_settings["wan6_6to4"] = {
                "ipv4_address": get_option_named(network_data, "network", "wan6", "ipaddr", "")
            }
        elif wan6_settings["wan6_type"] == "6in4":
            wan6_settings["wan6_6in4"] = {
                "ipv6_prefix": unwrap_list(get_option_named(network_data, "network", "wan6", "ip6prefix", "")),
                "mtu": int(get_option_named(network_data, "network", "wan6", "mtu", "1480")),
                "server_ipv4": get_option_named(network_data, "network", "wan6", "peeraddr", ""),
                "ipv6_address": unwrap_list(get_option_named(network_data, "network", "wan6", "ip6addr", "")),
            }
            tunnel_id = get_option_named(network_data, "network", "wan6", "tunnelid", "")
            username = get_option_named(network_data, "network", "wan6", "username", "")
            password = get_option_named(network_data, "network", "wan6", "password", "")
            wan6_settings["wan6_6in4"]["dynamic_ipv4"] = {}
            if tunnel_id and username and password:
                wan6_settings["wan6_6in4"]["dynamic_ipv4"]["enabled"] = True
                wan6_settings["wan6_6in4"]["dynamic_ipv4"]["tunnel_id"] = tunnel_id
                wan6_settings["wan6_6in4"]["dynamic_ipv4"]["username"] = username
                wan6_settings["wan6_6in4"]["dynamic_ipv4"]["password_or_key"] = password
            else:
                wan6_settings["wan6_6in4"]["dynamic_ipv4"]["enabled"] = False

        custom_mac = WanUci._fetch_mac_address(network_data)

        from foris_controller_backends.networks import NetworksUci

        networks = NetworksUci()
        networks_settings = networks.get_settings()
        wan = networks_settings["networks"]["wan"]

        mac_address = ""
        try:
            mac_address = wan[0]["macaddr"]
        except IndexError:
            logger.error("Device cannot detect wan interface.")

        mac_settings = {"custom_mac_enabled": False, "mac_address": mac_address}

        if custom_mac:
            mac_settings.update({"custom_mac_enabled": True, "custom_mac": custom_mac})

        # VLANs
        wan_ports = [e["id"] for e in wan if e["type"] == "eth"]
        wan_vlans = get_vlans(network_data, "wan")
        if not wan_vlans and wan_ports:
            wan_vlans = [{"interface": wan_ports[0], "default": True}]
        vlan_settings = {"available_interfaces": wan_ports, "vlans": wan_vlans}

        qos = {}
        qos["enabled"] = parse_bool(get_option_named(sqm_data, "sqm", WanUci._LNAME, "enabled", "0"))
        qos["upload"] = int(get_option_named(sqm_data, "sqm", WanUci._LNAME, "upload", 1024))
        qos["download"] = int(get_option_named(sqm_data, "sqm", WanUci._LNAME, "download", 1024))
        return {
            "wan_settings": wan_settings,
            "wan6_settings": wan6_settings,
            "mac_settings": mac_settings,
            "interface_count": NetworksUci.get_interface_count(network_data, wireless_data, "wan"),
            "interface_up_count": NetworksUci.get_interface_count(network_data, wireless_data, "wan", True),
            "qos": qos,
            "vlan_settings": vlan_settings,
        }

    @staticmethod
    def _fetch_mac_address(network_data: dict) -> str:
        """Backward compatible reading of both OpenWrt 19.07 and 21.02 config style.

        Prefer the new way (21.02) and try that first.
        """
        if section_exists(network_data, "network", "dev_wan"):
            return get_option_named(network_data, "network", "dev_wan", "macaddr", "")

        # try to fallback on `interface 'wan'`, i.e. OpenWrt 19.07 style config syntax
        return get_option_named(network_data, "network", "wan", "macaddr", "")

    def update_settings(self, wan_settings, wan6_settings, mac_settings, qos=None, vlan_settings=None) -> dict:
        if vlan_settings and (reasons := validate_vlans(vlan_settings["vlans"], available_interfaces("wan"))):
            return {"result": False, "reason": reasons}

        with UciBackend() as backend:
            # WAN
            wan_type = wan_settings["wan_type"]
            backend.add_section("network", "interface", "wan")
            backend.set_option("network", "wan", "proto", wan_type)
            if wan_type == "dhcp":
                if "hostname" in wan_settings["wan_dhcp"]:
                    backend.set_option("network", "wan", "hostname", wan_settings["wan_dhcp"]["hostname"])
                else:
                    backend.del_option("network", "wan", "hostname", fail_on_error=False)

            elif wan_type == "static":
                backend.set_option("network", "wan", "ipaddr", wan_settings["wan_static"]["ip"])
                backend.set_option("network", "wan", "netmask", wan_settings["wan_static"]["netmask"])
                backend.set_option("network", "wan", "gateway", wan_settings["wan_static"]["gateway"])
                dns = [
                    wan_settings["wan_static"][name] for name in ("dns2", "dns1") if name in wan_settings["wan_static"]
                ]  # dns with higher priority should be added last
                backend.replace_list("network", "wan", "dns", dns)

            elif wan_type == "pppoe":
                backend.set_option("network", "wan", "username", wan_settings["wan_pppoe"]["username"])
                backend.set_option("network", "wan", "password", wan_settings["wan_pppoe"]["password"])

            # WAN6
            wan6_type = wan6_settings["wan6_type"]
            backend.add_section("network", "interface", "wan6")
            backend.set_option("network", "wan6", "device", "@wan")
            backend.set_option("network", "wan6", "proto", wan6_type)

            backend.del_option("network", "wan6", "ip6prefix", fail_on_error=False)

            # disable rule for 6in4 + cleanup
            if wan6_type != "6in4":
                for item in ["tunnelid", "username", "password", "peeraddr", "mtu", "ip6addr"]:
                    backend.del_option("network", "wan6", item, fail_on_error=False)
                backend.add_section("firewall", "rule", "turris_wan_6in4_rule")
                backend.set_option("firewall", "turris_wan_6in4_rule", "enabled", store_bool(False))

            # disable rule for 6to4 + cleanup
            if wan6_type != "6to4":
                backend.add_section("firewall", "rule", "turris_wan_6to4_rule")
                backend.set_option("firewall", "turris_wan_6to4_rule", "enabled", store_bool(False))

            if wan6_type == "static":
                backend.set_option("network", "wan6", "ip6addr", wan6_settings["wan6_static"]["ip"])
                backend.add_to_list(
                    "network", "wan6", "ip6prefix", parse_to_list(wan6_settings["wan6_static"]["network"])
                )
                backend.set_option("network", "wan6", "ip6gw", wan6_settings["wan6_static"]["gateway"])
                dns = [
                    wan6_settings["wan6_static"][name]
                    for name in ("dns2", "dns1")
                    if name in wan6_settings["wan6_static"]
                ]  # dns with higher priority should be added last
                backend.replace_list("network", "wan6", "dns", dns)
            elif wan6_type == "dhcpv6":
                new_duid = wan6_settings["wan6_dhcpv6"]["duid"]
                if new_duid:
                    backend.set_option("network", "wan6", "clientid", new_duid)
                else:
                    backend.del_option("network", "wan6", "clientid", fail_on_error=False)
            elif wan6_type == "6to4":
                mapped_ipv4 = wan6_settings["wan6_6to4"]["ipv4_address"]
                backend.set_option("network", "lan", "ip6assign", "60")
                if mapped_ipv4:
                    backend.set_option("network", "wan6", "ipaddr", mapped_ipv4)
                else:
                    backend.del_option("network", "wan6", "ipaddr", fail_on_error=False)

                backend.add_section("firewall", "rule", "turris_wan_6to4_rule")
                backend.set_option("firewall", "turris_wan_6to4_rule", "enabled", store_bool(True))
                backend.set_option("firewall", "turris_wan_6to4_rule", "proto", "ipv6")
                backend.set_option("firewall", "turris_wan_6to4_rule", "src_ip", "192.88.99.1")
                backend.set_option("firewall", "turris_wan_6to4_rule", "target", "ACCEPT")
                backend.set_option("firewall", "turris_wan_6to4_rule", "src", "wan")

            elif wan6_type == "6in4":
                backend.set_option("network", "wan6", "mtu", wan6_settings["wan6_6in4"]["mtu"])
                backend.set_option("network", "wan6", "peeraddr", wan6_settings["wan6_6in4"]["server_ipv4"])
                backend.replace_list(
                    "network", "wan6", "ip6addr", parse_to_list(wan6_settings["wan6_6in4"].get("ipv6_address", ""))
                )

                if wan6_settings["wan6_6in4"]["ipv6_prefix"]:
                    backend.add_to_list(
                        "network", "wan6", "ip6prefix", parse_to_list(wan6_settings["wan6_6in4"]["ipv6_prefix"])
                    )
                else:
                    backend.del_option("network", "wan6", "ip6prefix", fail_on_error=False)

                if wan6_settings["wan6_6in4"]["dynamic_ipv4"]["enabled"]:
                    backend.set_option(
                        "network",
                        "wan6",
                        "tunnelid",
                        wan6_settings["wan6_6in4"]["dynamic_ipv4"]["tunnel_id"],
                    )
                    backend.set_option(
                        "network",
                        "wan6",
                        "username",
                        wan6_settings["wan6_6in4"]["dynamic_ipv4"]["username"],
                    )
                    backend.set_option(
                        "network",
                        "wan6",
                        "password",
                        wan6_settings["wan6_6in4"]["dynamic_ipv4"]["password_or_key"],
                    )
                else:
                    for item in ["tunnelid", "username", "password"]:
                        backend.del_option("network", "wan6", item, fail_on_error=False)

                backend.add_section("firewall", "rule", "turris_wan_6in4_rule")
                backend.set_option("firewall", "turris_wan_6in4_rule", "enabled", store_bool(True))
                backend.set_option("firewall", "turris_wan_6in4_rule", "family", "ipv4")
                backend.set_option("firewall", "turris_wan_6in4_rule", "proto", "41")
                backend.set_option("firewall", "turris_wan_6in4_rule", "target", "ACCEPT")
                backend.set_option("firewall", "turris_wan_6in4_rule", "src", "wan")
                backend.set_option(
                    "firewall",
                    "turris_wan_6in4_rule",
                    "src_ip",
                    wan6_settings["wan6_6in4"]["server_ipv4"],
                )
            else:
                # remove extra fields (otherwise it will mess with other settings)
                for field in ["ip6prefix", "ip6addr", "ip6gw"]:
                    backend.del_option("network", "wan6", field, fail_on_error=False)

            # disable/enable ipv6 on wan interface
            if wan6_type == "none":
                backend.set_option("network", "wan", "ipv6", store_bool(False))
                backend.set_option("resolver", "common", "net_ipv6", store_bool(False))
            else:
                backend.set_option("network", "wan", "ipv6", store_bool(True))
                backend.set_option("resolver", "common", "net_ipv6", store_bool(True))

            # create new `device dev_wan` section in case there is none and wasn't created through migration
            network_data = backend.read("network")
            # (wan has no device when there is no port assigned to it)
            wan_device = get_option_named(network_data, "network", "wan", "device", "")
            if wan_device:
                backend.add_section("network", "device", "dev_wan")
                # the device section describes the physical port, not the VLAN device
                backend.set_option("network", "dev_wan", "name", parse_vlan_device(network_data, wan_device)[0])

                # MAC
                if mac_settings["custom_mac_enabled"]:
                    backend.set_option("network", "dev_wan", "macaddr", mac_settings["custom_mac"])
                else:
                    backend.del_option("network", "dev_wan", "macaddr", fail_on_error=False)

            # handle VLAN ID
            if vlan_settings:
                wan_device = set_wan_vlans(backend, vlan_settings["vlans"])

            if qos:
                try:
                    if qos.get("enabled"):
                        backend.add_section("sqm", "queue", WanUci._LNAME)
                        backend.set_option("sqm", WanUci._LNAME, "interface", wan_device)
                        backend.set_option("sqm", WanUci._LNAME, "download", qos["download"])
                        backend.set_option("sqm", WanUci._LNAME, "upload", qos["upload"])
                        backend.set_option("sqm", WanUci._LNAME, "script", "piece_of_cake.qos")
                    backend.set_option("sqm", WanUci._LNAME, "enabled", store_bool(qos["enabled"]))
                except UciException:
                    logger.error("Unable to create sqm record for WAN")
            if vlan_settings:
                # the record is bound to the device that carries the traffic even when qos is not in the request
                update_sqm_wan_interface(backend, wan_device)
        # update wizard passed in foris web (best effort)
        try:
            from foris_controller_backends.web import WebUciCommands

            WebUciCommands.update_passed("wan")
        except UciException:
            pass

        MaintainCommands().restart_network()

        return {"result": True}

    def update_unconfigured_wan_to_default(self) -> bool:
        """
        Updates wan if it was not configured to get IP address via DHCP

        :returns: True if wan configuration was changed
        """
        with UciBackend() as backend:
            network_data = backend.read("network")
            wan_proto = get_option_named(network_data, "network", "wan", "proto")
            wan_device = get_option_named(network_data, "network", "wan", "device", "")

        if wan_proto == "none" and wan_device:
            self.update_settings(
                wan_settings={"wan_type": "dhcp", "wan_dhcp": {}},
                wan6_settings={"wan6_type": "dhcpv6", "wan6_dhcpv6": {"duid": ""}},
                mac_settings={"custom_mac_enabled": False},
            )
            return True
        return False


class WanTestCommands(AsyncCommand):
    class TestResult(str, Enum):
        UNKNOWN = "UNKNOWN"
        FAILED = "FAILED"
        OK = "OK"

        @classmethod
        def _missing_(cls, value):
            return cls.FAILED

    FIELDS = ("ipv6", "ipv6_gateway", "ipv4", "ipv4_gateway", "dns", "dnssec")
    TEST_KIND_MAP = {
        "ipv4": ["IP4GATE", "IP4"],
        "ipv6": ["IP6GATE", "IP6"],
        "dns": ["IP4GATE", "IP4", "IP6GATE", "IP6", "DNS", "DNSSEC"],  # IP has to be working
    }

    def connection_test_status(self, process_id):
        """Get the status of some connection test
        :param process_id: test process identifier
        :type process_id: str
        :returns: data about test process
        :rtype: dict
        """

        with self.lock.readlock:
            if process_id not in self.processes:
                return {"status": "not_found"}
            process_data = self.processes[process_id]

        exited = process_data.get_exited()

        data = {e: False for e in WanTestCommands.FIELDS} if exited else {}
        for record in process_data.read_all_data():
            for option, res in record["data"].items():
                data[option] = res or data.get(option, False)

        return {"status": "finished" if process_data.get_exited() else "running", "data": data}

    def connection_test_trigger(self, test_kinds, notify_function, exit_notify_function, reset_notify_function):
        """Executes connection test in asyncronous mode

        This means that we don't wait for the test results. Only a test id is returned.
        This id can be used in other queries.

        :param test_kinds: which kinds of tests should be run (ipv4, ipv6, dns)
        :type test_kinds: array of str
        :param notify_function: function which is used to send notifications back to client
        :type notify_function: callable
        :param exit_notify_function: function which is used to send notifications back to client
                                     when test exits
        :type exit_notify_function: callable
        :param reset_notify_function: function which resets notification connection
        :type reset_notify_function: callable
        :returns: test id
        :rtype: str

        """
        logger.debug("Starting connection test.")

        # generate a notification handler
        def handler_gen(regex, option):
            def handler(matched, process_data):
                status = WanTestCommands.TestResult(matched.group(1))
                res = {"test_id": process_data.id, "data": {option: status}}
                process_data.append_data(res)
                notify_function(res)

            return regex, handler

        # handler which will be called when the test exits
        def handler_exit(exit_data):
            processed_data = exit_data.read_all_data()

            data = {e: "UNKNOWN" for e in WanTestCommands.FIELDS}

            for record in processed_data:
                for option, res in record["data"].items():
                    data[option] = WanTestCommands.TestResult(res)

            exit_notify_function({"test_id": exit_data.id, "data": data, "passed": exit_data.get_retval() == 0})
            logger.debug("Connection test finished: (retval=%d)" % exit_data.get_retval())

        # prepare test kinds
        cmd_line_kinds = []
        for kind in test_kinds:
            cmd_line_kinds.extend(self.TEST_KIND_MAP[kind])

        process_id = self.start_process(
            ["/sbin/check_connection"] + list(set(cmd_line_kinds)),
            [
                handler_gen(r"^IPv6: (\w+)", "ipv6"),
                handler_gen(r"^IPv6 Gateway: (\w+)", "ipv6_gateway"),
                handler_gen(r"^IPv4: (\w+)", "ipv4"),
                handler_gen(r"^IPv4 Gateway: (\w+)", "ipv4_gateway"),
                handler_gen(r"DNS: (\w+)", "dns"),
                handler_gen(r"DNSSEC: (\w+)", "dnssec"),
            ],
            handler_exit,
            reset_notify_function,
        )

        logger.debug("Connection test started '%s'." % process_id)
        return process_id


class WanStatusCommands(BaseCmdLine, BaseFile):
    DUID_STATUS_FILE = "/var/run/odhcp6c-duid"

    def get_status(self):
        """network info enriched by DUID"""
        from foris_controller_backends.networks import NetworksCmd

        if not (network_info := NetworksCmd().get_network_info("wan")):
            logger.error("Failed to obtain network info for wan")
            raise GenericError("Failed to obtain network info")

        if network_info6 := NetworksCmd().get_network_info("wan6"):
            network_info["up6"] = network_info6["up"]
            network_info["proto6"] = network_info6["proto"]
            network_info["ipv6"] = network_info6["ipv6"]
        else:
            logger.warning("Failed to obtain network info for wan6")
            network_info["up6"] = False
            network_info["proto6"] = "none"

        # try to figure out duid (best effort)
        device = network_info.get("device", None)
        network_info["duid"] = ""
        if device:
            duid_path = "%s.%s" % (WanStatusCommands.DUID_STATUS_FILE, device)
            try:
                network_info["duid"] = self._file_content(duid_path).strip()
            except OSError:
                pass

        return network_info
