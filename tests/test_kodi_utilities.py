import sys

from resources.lib import kodiUtilities

xbmcgui_mock = sys.modules["xbmcgui"]
xbmcaddon_mock = sys.modules["xbmcaddon"]


def test_notification():
    assert not xbmcgui_mock.Dialog().notification.called
    kodiUtilities.notification("header", "message")
    assert xbmcgui_mock.Dialog().notification.called


def test_showSettings():
    assert not xbmcaddon_mock.Addon().openSettings.called
    kodiUtilities.showSettings()
    assert xbmcaddon_mock.Addon().openSettings.called
