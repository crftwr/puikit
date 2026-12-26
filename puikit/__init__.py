"""PuiKit — a capability-based Python UI framework for TUI and GUI."""

from ._accessibility import Accessible, AccessiblePart
from .backend import (
    Backend,
    CapabilityNotSupported,
    DEFAULT_STYLE,
    DeviceScreen,
    MainWindowHandle,
    Style,
    TextAttribute,
    WindowHandle,
    WindowStyle,
)
from .clipboard import ClipboardFiles
from .capability import (
    CapabilityProfile,
    PROFILE_GAME,
    PROFILE_GUI_DESKTOP,
    PROFILE_GUI_WEB,
    PROFILE_MOBILE,
    PROFILE_TUI,
)
from .easing import EASINGS, Easing, resolve as resolve_easing
from .event import Event, EventType
from .font import Font, FontSlant, FontWeight
from .background import Pass, Scene, Shader, ShaderTexture, Target, Wallpaper
from .layout import HSplit, Item, VSplit
from .menu import SEPARATOR, Menu, MenuItem, MenuSeparator
from .panel import TOP_LEVEL, DrawContext, LayerGroup, Panel, Rect
from .posteffect import CRT, PRESETS, PostEffect
from .theme import THEME_GUI, THEME_TUI, Theme, derive_theme, lift, mix, theme_for

#: Single source of truth for the version string -- the ONLY place the literal
#: appears in this repo. Bumping the version means editing this line and nothing
#: else: pyproject.toml derives it via its dynamic ``version``
#: (``attr = "puikit.__version__"``), so packaging metadata and ``puikit
#: .__version__`` can no longer disagree. (They did once: 1.0.2 was released
#: with this line left at 1.0.1.)
__version__ = "1.62.0"
__all__ = [
    "Accessible",
    "AccessiblePart",
    "Backend",
    "ClipboardFiles",
    "DeviceScreen",
    "MainWindowHandle",
    "Pass",
    "Scene",
    "Shader",
    "ShaderTexture",
    "Target",
    "Wallpaper",
    "CapabilityNotSupported",
    "CapabilityProfile",
    "DEFAULT_STYLE",
    "DrawContext",
    "EASINGS",
    "Easing",
    "Event",
    "EventType",
    "Font",
    "FontSlant",
    "FontWeight",
    "HSplit",
    "Item",
    "LayerGroup",
    "Menu",
    "MenuItem",
    "MenuSeparator",
    "Panel",
    "PostEffect",
    "CRT",
    "PRESETS",
    "PROFILE_GAME",
    "PROFILE_GUI_DESKTOP",
    "PROFILE_GUI_WEB",
    "PROFILE_MOBILE",
    "PROFILE_TUI",
    "TOP_LEVEL",
    "Rect",
    "SEPARATOR",
    "Style",
    "WindowHandle",
    "WindowStyle",
    "TextAttribute",
    "THEME_GUI",
    "THEME_TUI",
    "Theme",
    "derive_theme",
    "lift",
    "mix",
    "resolve_easing",
    "theme_for",
    "VSplit",
]

# SceneFrame left the public API in 1.54: it is what a layer-1 draw gets, and
# layer 1 is internal (puikit.gpu._device).
def _scene_frame():
    from .background import SceneFrame
    return SceneFrame


from ._deprecation import module_getattr as _module_getattr  # noqa: E402

__getattr__ = _module_getattr("puikit", {
    "SceneFrame": (_scene_frame, "a render graph (Scene(graph=), SceneView(graph=))", "1.56"),
})
