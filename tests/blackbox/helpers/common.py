# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2023, CZ.NIC z.s.p.o. (https://www.nic.cz/)

from types import ModuleType

from foris_controller_testtools.fixtures import UCI_CONFIG_DIR_PATH


def get_uci_backend_data(uci: ModuleType) -> dict:
    """Fetch raw config data from UCI backend."""
    with uci.UciBackend(UCI_CONFIG_DIR_PATH) as backend:
        data = backend.read()

    return data


def query_infrastructure(infrastructure, message: dict, expect_success: bool = True) -> dict:
    """Send message through infrastructure and check for errors based on expected result (success, failure).

    Succesful query should not contain errors, while failure should contain errors.
    Return whole response (dict), if assertions passes.
    """
    res = infrastructure.process_message(message)
    if not expect_success:
        assert "errors" in res.keys()
    else:
        assert "errors" not in res.keys()

    return res


def get_network_ports(infrastructure) -> dict[str, list[str]]:
    """Get ids of configurable ports assigned to networks (wan, lan, guest, none)."""
    res = query_infrastructure(infrastructure, {"module": "networks", "action": "get_settings", "kind": "request"})
    return {name: [e["id"] for e in records if e["configurable"]] for name, records in res["data"]["networks"].items()}


def set_network_ports(infrastructure, wan: list[str], lan: list[str], guest: list[str], none: list[str]) -> None:
    """Assign ports to networks using networks.update_settings."""
    res = query_infrastructure(
        infrastructure,
        {
            "module": "networks",
            "action": "update_settings",
            "kind": "request",
            "data": {
                "firewall": {"ssh_on_wan": False, "http_on_wan": False, "https_on_wan": False},
                "networks": {"wan": wan, "lan": lan, "guest": guest, "none": none},
            },
        },
    )
    assert res["data"] == {"result": True}


def get_vlan_settings(infrastructure, module: str) -> dict:
    """Get `vlan_settings` from `get_settings` of the module (wan, lan, guest)."""
    res = query_infrastructure(infrastructure, {"module": module, "action": "get_settings", "kind": "request"})
    return res["data"]["vlan_settings"]


def update_vlans(
    infrastructure, module: str, request: dict, vlans: list[dict], reason: list[dict] | None = None
) -> None:
    """Send `update_settings` of the module with `vlan_settings` and check the result of the update.

    The update is expected to pass, unless the expected `reason` of the failure is provided.
    """
    res = query_infrastructure(
        infrastructure,
        {
            "module": module,
            "action": "update_settings",
            "kind": "request",
            "data": {**request, "vlan_settings": {"vlans": vlans}},
        },
    )
    if reason is None:
        assert res["data"] == {"result": True}
    else:
        assert res["data"] == {"result": False, "reason": reason}
