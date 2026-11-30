import configparser

from common.LNG import G
from common.config import getSettings, updateSettings
from controller.baseController import BaseHandler, handle_request


class Settings(BaseHandler):
    @handle_request
    def get(self, req):
        return getSettings()

    @handle_request
    def put(self, req):
        if set(req) - {'settings', '__lang', '__user'}:
            raise ValueError(G('runtime_settings_invalid'))
        try:
            return updateSettings(req.get('settings'))
        except (OSError, configparser.Error, UnicodeDecodeError):
            # Parser errors may contain entire lines from this private file.
            raise ValueError(G('runtime_settings_write_failed')) from None
        except ValueError:
            raise ValueError(G('runtime_settings_invalid')) from None
