import sys
from unittest import mock


class WindowXMLDialog:
    pass


for module_name in ("xbmc", "xbmcaddon", "xbmcgui"):
    sys.modules.setdefault(module_name, mock.Mock())
sys.modules["xbmcgui"].WindowXMLDialog = WindowXMLDialog
sys.modules["xbmcaddon"].Addon.return_value.getAddonInfo.return_value = "3.8.2"
