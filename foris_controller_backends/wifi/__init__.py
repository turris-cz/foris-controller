#
# foris-controller
# Copyright (C) 2018-2025 CZ.NIC, z.s.p.o. (http://www.nic.cz/)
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
import re
import typing
from dataclasses import asdict, dataclass, field
from enum import Enum

from foris_controller.exceptions import (
    BackendCommandFailed,
    UciException,
    UciRecordNotFound,
)
from foris_controller_backends.cmdline import BaseCmdLine
from foris_controller_backends.guest import GuestUci
from foris_controller_backends.maintain import MaintainCommands
from foris_controller_backends.networks import NetworksUci
from foris_controller_backends.ubus import UbusBackend
from foris_controller_backends.uci import (
    UciBackend,
    get_option_anonymous,
    get_sections_by_type,
    parse_bool,
    store_bool,
)

logger = logging.getLogger(__name__)


class Band(str, Enum):
    G2 = "2g"
    G5 = "5g"
    G6 = "6g"

    @classmethod
    def from_frequency(cls, freq: int) -> typing.Optional["Band"]:
        if 2412 <= freq <= 2484:
            return Band.G2
        elif 5160 <= freq < 5925:
            return Band.G5
        elif 5925 <= freq <= 7125:
            return Band.G6
        else:
            return None

    @property
    def htmodes(self) -> list[str]:
        """Band to htmode mapping

        Note that the order of modes matters here.
        Users will select mode from a list based on this order.
        """
        match self:
            case Band.G2:
                return [
                    "EHT20",
                    "EHT40",
                    "HE20",
                    "HE40",
                    "HT20",
                    "HT40",
                ]
            case Band.G5:
                return [
                    "HT20",
                    "HT40",
                    "VHT20",
                    "VHT40",
                    "VHT80",
                    "VHT160",
                    "HE20",
                    "HE40",
                    "HE80",
                    "HE160",
                    "EHT20",
                    "EHT40",
                    "EHT80",
                    "EHT160",
                ]
            case Band.G6:
                # 6G + VHT* + HT* modes caused fallback to 5G via hostapd
                return [
                    "HE20",
                    "HE40",
                    "HE80",
                    "HE160",
                    "EHT20",
                    "EHT40",
                    "EHT80",
                    "EHT160",
                    "EHT240",
                    "EHT320",
                ]

    @property
    def default_htmode(self) -> str:
        match self:
            case Band.G6:
                return "HE20"
            case _:
                return "NOHT"


@dataclass
class Channel:
    number: int
    frequency: int
    radar: bool = False  # iwinfo/rpcd doesn't return DFS flags; use False for compatibility


@dataclass
class BandData:
    band: Band
    available_channels: list[Channel] = field(default_factory=list)
    available_htmodes: list[str] = field(default_factory=list)
    available_multilink: bool = False


def get_default_enc_mode(band: str) -> str:
    if band == Band.G6:
        return "WPA3"
    else:
        return "WPA2/3"


class WifiUci:
    WIFI_ENC_MODES_TO_UCI = {
        "WPA2": "psk2+ccmp",
        "WPA3": "sae",
        "WPA2/3": "sae-mixed",
    }
    # reverse lookup of json schema values and uci config values
    WIFI_ENC_UCI_TO_MODES = {v: k for k, v in WIFI_ENC_MODES_TO_UCI.items()}
    WIFI_UCI_DEFAULT_ENC_MODE = "sae-mixed"
    DEFAULT_CHANNELS = {
        Band.G2: 11,
        Band.G5: 36,
        Band.G6: 37,
    }

    @staticmethod
    def set_guest_wifi_disabled(backend):
        """Should disable all guest wifi networks
        :param backend: backend controller instance
        :type backend: foris_controller_backends.uci.UciBackend
        """
        try:
            wifi_data = backend.read("wireless")
            sections = get_sections_by_type(wifi_data, "wireless", "wifi-iface")
        except (UciException, UciRecordNotFound):
            return  # no wifi sections -> no guest wifi is running

        for section in sections:
            if section["data"].get("network") == "guest_turris":
                backend.set_option("wireless", section["name"], "disabled", store_bool(True))

    @staticmethod
    def _used_guest_ifname_indexes(data) -> set[int]:
        """Numeric suffixes of the guest interface names that are already deployed.

        :returns: Set of used guest interface indexes
        """
        res = set()
        for section in get_sections_by_type(data, "wireless", "wifi-iface"):
            if match := re.match(r"guest_turris_(\d+)$", section["data"].get("ifname", "")):
                res.add(int(match.group(1)))
        return res

    @staticmethod
    def _get_device_bands(device_name: str) -> list[BandData]:
        request_msg = {"device": device_name}
        iwinfo_data = UbusBackend.call_ubus("iwinfo", "info", request_msg)
        if not iwinfo_data:
            return []

        freq_data = UbusBackend.call_ubus("iwinfo", "freqlist", request_msg)
        if not freq_data:
            return []

        band_list = WifiUci._get_frequencies(freq_data, device_name)

        res = []
        for band_data in band_list:
            if not band_data.available_channels:
                continue

            # sometime hw may claim that it supports htmodes
            # which are not compatible e.g. 2g -> VTH20
            # this will filter out such cases
            band_htmodes = [e for e in band_data.band.htmodes if e in iwinfo_data["htmodes"]]
            # default should be always included (usually NOHT)
            if band_data.band.default_htmode not in band_htmodes:
                band_htmodes = [band_data.band.default_htmode] + band_htmodes
            band_data.available_htmodes = band_htmodes
            band_data.available_multilink = bool(iwinfo_data.get("mlo_cap"))
            res.append(band_data)
        return res

    @staticmethod
    def _get_frequencies(freq_data, device_name: str) -> list[BandData]:
        """Get available frequencies sorted into frequency bands

        Return frequencies for both 2.4 GHz, 5 GHz and 6 GHz.
        """
        data = {band: BandData(band) for band in Band}

        for freq in freq_data["results"]:
            channel = Channel(
                number=freq["channel"],
                frequency=freq["mhz"],
            )

            if band := Band.from_frequency(channel.frequency):
                data[band].available_channels.append(channel)
            else:
                logger.warning(
                    "%s: Frequency '%d MHz' does not fit supported bands (2.4 & 5 & 6 GHz)",
                    device_name,
                    channel.frequency,
                )

        return sorted(data.values(), key=lambda e: e.band.value)

    def _prepare_wifi_device(self, device, interface, guest_interface, turrishw_interfaces_map):
        # read data from uci
        device_name = device["name"]
        enabled = not (
            parse_bool(device["data"].get("disabled", "0")) or parse_bool(interface["data"].get("disabled", "0"))
        )
        ssid = interface["data"].get("ssid", "Turris")
        hidden = parse_bool(interface["data"].get("hidden", "0"))
        password = interface["data"].get("key", "")
        band = device["data"].get("band", Band.G2)
        if not (htmode := device["data"].get("htmode", None)):
            try:
                htmode = Band(band).default_htmode
            except ValueError:
                htmode = Band.G2.default_htmode

        current_channel = device["data"].get("channel", WifiUci.DEFAULT_CHANNELS[band])
        current_channel = 0 if current_channel == "auto" else int(current_channel)
        default_uci_enc_mode = self.WIFI_ENC_MODES_TO_UCI[get_default_enc_mode(band)]
        wifi_encryption = interface["data"].get("encryption", default_uci_enc_mode)
        ieee80211w = interface["data"].get("ieee80211w")
        ieee80211w_disabled = ieee80211w == "0"  # "1", "2" or unset means that ieee80211w will be enabled in some way

        # compatibility with many different WPA2 mode names that are allowed in OpenWrt
        # "psk2*" -> WPA2
        if wifi_encryption.startswith("psk2"):
            wifi_encryption = "psk2+ccmp"

        # Check whether we are reading initial OpenWrt (21.02) wifi config,
        # which means that either wifi is not configured yet or it was reset to OpenWrt defaults
        # defaults: disabled wifi and encryption is "none"
        if not enabled and wifi_encryption == "none":
            # In case we have default OpenWrt config, return Turris OS prefered encryption mode,
            # so it will be the initial choice in reForis for the first time wifi setup
            wifi_encryption = default_uci_enc_mode

        derived_guest = "%s-guest" % ssid if len("%s-guest" % ssid) <= 32 else "Turris-guest"
        if guest_interface:
            guest_enabled = not parse_bool(guest_interface["data"].get("disabled", "0"))
            guest_ssid = guest_interface["data"].get("ssid", derived_guest)
            guest_password = guest_interface["data"].get("key", "")
            guest_wifi_encryption = guest_interface["data"].get("encryption", default_uci_enc_mode)
            # compatibility with many different WPA2 mode names that are allowed in OpenWrt
            # "psk2*" -> WPA2
            if guest_wifi_encryption.startswith("psk2"):
                guest_wifi_encryption = "psk2+ccmp"
        else:
            guest_enabled = False
            guest_ssid = derived_guest
            guest_password = ""
            guest_wifi_encryption = default_uci_enc_mode

        bands = WifiUci._get_device_bands(device_name)
        if not bands:
            # unable to determine wifi device name
            return None

        res = {
            "device_name": device_name,
            "enabled": enabled,
            "SSID": ssid,
            "channel": current_channel,
            "hidden": hidden,
            "band": band,
            "htmode": htmode,
            "encryption": self.WIFI_ENC_UCI_TO_MODES.get(wifi_encryption, "custom"),
            "ieee80211w_disabled": False,
            "password": password,
            "guest_wifi": {
                "enabled": guest_enabled,
                "SSID": guest_ssid,
                "password": guest_password,
                "encryption": self.WIFI_ENC_UCI_TO_MODES.get(guest_wifi_encryption, "custom"),
            },
            "available_bands": [asdict(e) for e in bands],
        }

        if res["encryption"] in ("WPA2/3", "WPA3"):  # we don't care about 802.11w outside of WPA3
            res["ieee80211w_disabled"] = ieee80211w_disabled

        # Try to detect slot and bus of wifi device
        if path := device["data"].get("path"):
            for hw_path in turrishw_interfaces_map.keys():
                # 'soc@0/20000000.pci/pci0002:00/0002:00:00.0/0002:01:00.0' in
                # 'soc@0/20000000.pci/pci0002:00/0002:00:00.0/0002:01:00.0/net/phy01.0-ap0'
                if path in hw_path:
                    res["slot"] = turrishw_interfaces_map[hw_path]["slot"]
                    res["bus"] = turrishw_interfaces_map[hw_path]["bus"]

        return res

    def _get_device_sections(self, data):
        return [e for e in get_sections_by_type(data, "wireless", "wifi-device") if not e["anonymous"]]

    def _get_interface_sections_from_device_section(self, data, device_section):
        # first section is interface
        interface = [
            e
            for e in get_sections_by_type(data, "wireless", "wifi-iface")
            if e["data"].get("device") == device_section["name"]
            and (e["anonymous"] or not e["name"].startswith("guest_iface_"))
        ][0]
        # first non-anonymous section starting with 'guest_iface_' is guest wifi
        guest_interfaces = [
            e
            for e in get_sections_by_type(data, "wireless", "wifi-iface")
            if e["data"].get("device") == device_section["name"]
            and not e["anonymous"]
            and e["name"].startswith("guest_iface_")
        ]
        guest_interface = guest_interfaces[0] if guest_interfaces else None

        return interface, guest_interface

    def get_settings(self):
        """Get current wifi settings
        :returns: {"devices": [{...}]}
        "rtype: dict
        """
        devices = []
        try:
            turrishw_interfaces_map = {
                e["slot_path"]: e for e in NetworksUci.detect_interfaces()[1] if e.get("slot_path")
            }
        except Exception:
            turrishw_interfaces_map = {}
        try:
            with UciBackend() as backend:
                data = backend.read("wireless")
            device_sections = self._get_device_sections(data)
            for device_section in device_sections:
                interface, guest_interface = self._get_interface_sections_from_device_section(data, device_section)
                device = self._prepare_wifi_device(device_section, interface, guest_interface, turrishw_interfaces_map)
                if device:
                    devices.append(device)

        except (UciException, UciRecordNotFound):
            devices = []

        return {"devices": devices}

    def _update_wifi(
        self,
        backend: UciBackend,
        settings,
        device_section,
        interface_section,
        guest_interface_section,
        guest_ifname_index,
    ) -> bool | None:
        """
        :param backend: instance of UciBackend
        :param settings: requested settings
        :param device_section: device configuration
        :param interface_section: regular wifi (i.e. non-guest) interface configuration
        :param guest_interface_section: guest wifi interface configuration
        :param guest_ifname_index: suffix for guest interface name when it has to be created
        :returns: True/False if guest interface is enabled/disabled or None if wifi is disabled
        :rtype: None or bool
        """
        # sections are supposed to exist so there is no need to create them

        if not settings["enabled"]:
            # disable everything
            backend.set_option("wireless", device_section["name"], "disabled", store_bool(True))
            backend.set_option("wireless", interface_section["name"], "disabled", store_bool(True))
            if guest_interface_section:
                backend.set_option("wireless", guest_interface_section["name"], "disabled", store_bool(True))
            return None
        else:
            backend.set_option("wireless", device_section["name"], "disabled", store_bool(False))
            backend.set_option("wireless", interface_section["name"], "disabled", store_bool(False))
            # guest wifi is enabled elsewhere

        # device
        channel = "auto" if settings["channel"] == 0 else int(settings["channel"])
        backend.set_option("wireless", device_section["name"], "channel", channel)
        backend.set_option("wireless", device_section["name"], "band", settings["band"])
        backend.set_option("wireless", device_section["name"], "htmode", settings["htmode"])

        # interface
        backend.set_option("wireless", interface_section["name"], "ssid", settings["SSID"])
        backend.set_option("wireless", interface_section["name"], "network", "lan")
        backend.set_option("wireless", interface_section["name"], "mode", "ap")
        backend.set_option("wireless", interface_section["name"], "hidden", store_bool(settings["hidden"]))
        wifi_encryption = settings.get("encryption", get_default_enc_mode(settings["band"]))
        ieee80211w_disabled = settings.get("ieee80211w_disabled", False)
        if wifi_encryption != "custom":  # custom == keep wifi encryption configuration intact
            self._set_wifi_encryption(backend, interface_section["name"], wifi_encryption, ieee80211w_disabled)
        backend.set_option("wireless", interface_section["name"], "key", settings["password"])

        # guest interface
        if not guest_interface_section:
            guest_name = "guest_iface_" + settings["device_name"]
            guest_ifname = None
            # prepare guest network if it doesn't exist
            backend.add_section("wireless", "wifi-iface", guest_name)
        else:
            guest_name = guest_interface_section["name"]
            # the deployed interface name has to be kept, it may be referenced elsewhere
            guest_ifname = guest_interface_section["data"].get("ifname")

        if not guest_ifname:
            # the device name does not fit into IFNAMSIZ, so the name gets a numeric suffix
            guest_ifname = "guest_turris_%d" % guest_ifname_index

        if not settings["guest_wifi"]["enabled"]:
            # just add disabled and possibly update device if wifi-interface is newly created
            backend.set_option("wireless", guest_name, "disabled", store_bool(True))
            backend.set_option("wireless", guest_name, "device", device_section["name"])
            return False

        backend.set_option("wireless", guest_name, "disabled", store_bool(False))
        backend.set_option("wireless", guest_name, "device", device_section["name"])
        backend.set_option("wireless", guest_name, "mode", "ap")
        backend.set_option("wireless", guest_name, "ssid", settings["guest_wifi"]["SSID"])
        backend.set_option("wireless", guest_name, "network", "guest_turris")
        guest_wifi_encryption = settings["guest_wifi"].get("encryption", get_default_enc_mode(settings["band"]))
        if guest_wifi_encryption != "custom":  # custom == keep wifi encryption configuration intact
            # apply the same encryption settings as main SSID to guest SSID
            self._set_wifi_encryption(backend, guest_name, guest_wifi_encryption, ieee80211w_disabled)
        backend.set_option("wireless", guest_name, "key", settings["guest_wifi"]["password"])
        backend.set_option("wireless", guest_name, "ifname", guest_ifname)
        backend.set_option("wireless", guest_name, "isolate", store_bool(True))

        return True

    def _set_wifi_encryption(
        self, backend: UciBackend, if_name: str, wifi_encryption: str, ieee80211w_disabled: bool
    ) -> None:
        """Set wifi encryption mode and its related options
        :param backend: instance of UciBackend
        :param if_name: name of the interface (str)
        :param wifi_encryption: wifi encryption mode (str)
        """
        encryption_mode = self.WIFI_ENC_MODES_TO_UCI.get(wifi_encryption, self.WIFI_UCI_DEFAULT_ENC_MODE)
        backend.set_option("wireless", if_name, "encryption", encryption_mode)
        backend.set_option("wireless", if_name, "wpa_group_rekey", "86400")

        if encryption_mode in ("sae", "sae-mixed") and ieee80211w_disabled:
            # set ieee80211w only if WPA3 is used and ieee80211w is explicitly disabled
            backend.set_option("wireless", if_name, "ieee80211w", "0")
        else:
            backend.del_option("wireless", if_name, "ieee80211w", fail_on_error=False)

    @staticmethod
    def update_regulator_domain(data, backend, country_code):
        for section in get_sections_by_type(data, "wireless", "wifi-device"):
            backend.set_option("wireless", section["name"], "country", country_code)

    def update_settings(self, new_settings):
        """Updates current wifi settings
        :param new_settings: {"devices": [{...}]}
        "type new_settings: dict
        :returns: True on success False otherwise
        "rtype: bool
        """
        try:
            with UciBackend() as backend:
                data = backend.read("wireless")  # data were read to find corresponding sections
                device_sections = self._get_device_sections(data)
                used_guest_ifname_indexes = WifiUci._used_guest_ifname_indexes(data)

                enable_guest_network = False

                for device in new_settings["devices"]:
                    device_section = [e for e in device_sections if e["name"] == device["device_name"]][0]

                    if device["enabled"]:
                        # find corresponding band
                        bands = [
                            e
                            for e in WifiUci._get_device_bands(device_section["name"])
                            if e and e.band == device["band"]
                        ]
                        if len(bands) != 1:
                            raise ValueError()
                        band = bands[0]

                        # test channels (0 means auto)
                        if device["channel"] not in [0] + [e.number for e in band.available_channels]:
                            raise ValueError()
                        if device["htmode"] not in band.available_htmodes:
                            raise ValueError()

                    interface, guest_interface = self._get_interface_sections_from_device_section(data, device_section)

                    if guest_interface and guest_interface["data"].get("ifname"):
                        guest_ifname_index = None  # deployed name is kept
                    else:
                        guest_ifname_index = 0
                        while guest_ifname_index in used_guest_ifname_indexes:
                            guest_ifname_index += 1
                        used_guest_ifname_indexes.add(guest_ifname_index)

                    if self._update_wifi(
                        backend, device, device_section, interface, guest_interface, guest_ifname_index
                    ):
                        enable_guest_network = True

                if enable_guest_network:
                    GuestUci.enable_guest_network(backend)

                # update regulatory according to _country
                system_data = backend.read("system")  # _country stored by time.update_settings
                country_code = get_option_anonymous(system_data, "system", "system", 0, "_country", "00")
                WifiUci.update_regulator_domain(data, backend, country_code)

        except (IndexError, ValueError):
            return False  # device not found changes were not commited - no partial changes passed

        MaintainCommands().restart_network()

        return True


class WifiCmds(BaseCmdLine):
    def set_regulatory_domain(self, country: str | None) -> bool:
        """Sets regulatry domain for wifi cards
        :param country: country to be set or None, the None will cause that default 00 is set
        """
        country = country if country else "00"
        try:
            self._run_command_and_check_retval(["/usr/sbin/iw", "reg", "set", country], 0)
        except BackendCommandFailed:
            return False

        return True

    def reset(self):
        # export wireless config in case of any error
        with UciBackend() as backend:
            try:
                backup = backend.export_data("wireless")
            except UciException:
                backup = ""  # in case the wireless config is missing

        try:
            # clear wireless config
            with UciBackend() as backend:
                # detection can be performed only when empty wireless is present
                # import_data write to final conf immediatelly (not affected by commits)
                backend.import_data("", "wireless")
                # wifi config creates /etc/config/wireless and does not print output to stdout
                self._run_command_and_check_retval(["/sbin/wifi", "config"], 0)

        except Exception as e:
            logger.error("Exception occured during the reset '%r'", e)
            # try to restore the backup
            with UciBackend() as backend:
                backend.import_data(backup, "wireless")
            return False

        return True
