#
# foris-controller
# Copyright (C) 2017 CZ.NIC, z.s.p.o. (http://www.nic.cz/)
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

from foris_controller.handler_base import BaseMockHandler

from .. import Handler


class MockPasswordHandler(Handler, BaseMockHandler):
    guide_set = BaseMockHandler._manager.Value(bool, False)
    system_password = None
    foris_password = None

    filter_passwords = {
        b"password_from_haas": {"count": 101, "list": "haas"},
        b"password_from_other": {"count": 666, "list": "other"},
    }

    def check_foris_password(self, password):
        """Mocks password checking

        :param password: in plain text password
        :type password: str
        :returns: "good" / "bad" / "unset"
        :rtype: str
        """
        if MockPasswordHandler.foris_password is None:
            return "unset"
        return "good" if self.foris_password == password else "bad"

    def check_system_password(self, password):
        """Mocks system password checking

        :param password: in plain text password
        :type password: bytes
        :returns: "good" / "bad" / "unset"
        :rtype: str
        """
        if MockPasswordHandler.system_password is None:
            return "unset"
        return "good" if self.system_password == password else "bad"

    def set_foris_password(self, password):
        """Mocks password setting for foris

        :param password: plain text password
        :type password: str
        :returns: {result: True} or {result: False, list: ..., count: ...}
        :rtype: dict
        """
        if password in MockPasswordHandler.filter_passwords:
            res = {"result": False}
            res.update(**MockPasswordHandler.filter_passwords[password])
            return res

        MockPasswordHandler.foris_password = password
        MockPasswordHandler.guide_set.set(True)
        return {"result": True}

    def set_system_password(self, password):
        """Mocks password setting for system

        :param password: plain text password
        :type password: str
        :returns: {result: True} or {result: False, list: ..., count: ...}
        :rtype: dict
        """
        if password in MockPasswordHandler.filter_passwords:
            res = {"result": False}
            res.update(**MockPasswordHandler.filter_passwords[password])
            return res

        MockPasswordHandler.system_password = password
        return {"result": True}
