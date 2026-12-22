#
# foris-controller
# Copyright (C) 2019 CZ.NIC, z.s.p.o. (http://www.nic.cz/)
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

import base64
import logging

from foris_controller.handler_base import wrap_required_functions
from foris_controller.module_base import BaseModule


class PasswordModule(BaseModule):
    logger = logging.getLogger(__name__)

    def action_check(self, data):
        """Checks whether provided password (base64 encoded) matches the current one

        :param data: {"password": "<base64 string>", "type": "foris" / "system"}, type is optional
            and defaults to "foris"
        :type data: dict
        :returns: {"status": "good" / "bad" / "unset"}
        :rtype: dict
        """
        decoded = base64.b64decode(data["password"])
        if data.get("type", "foris") == "system":
            return {"status": self.handler.check_system_password(decoded)}
        return {"status": self.handler.check_foris_password(decoded)}

    def action_set(self, data):
        """Sets the password for foris web interface xor system

        :param data: {"password": "<base64 string>", "type": "foris" / "system"}
        :type data: dict
        :returns: {result: True} or {result: False, list: "...", "count": ... }
        :rtype: dict
        """
        decoded = base64.b64decode(data["password"])
        if data["type"] == "system":
            res = self.handler.set_system_password(decoded)
        elif data["type"] == "foris":
            res = self.handler.set_foris_password(decoded)
        else:
            raise NotImplementedError()

        if res["result"]:
            self.notify("set", {"type": data["type"]})
        return res


@wrap_required_functions(["check_foris_password", "check_system_password", "set_foris_password", "set_system_password"])
class Handler:
    pass
