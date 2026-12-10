"""Shared widget library. One implementation per widget, all backends."""

from ._input import MultiClickTracker
from .base import Widget
from .busy_indicator import BusyIndicator
from .button import Button
from .checkbox import Checkbox
from .combo_box import ComboBox
from .container import Container
from .dragbar import DragBar
from .drawer import Drawer, show_drawer
from .dropdown import DropDown
from .image import ImageView
from .json_view import JsonView
from .label import Label
from .layout_view import LayoutView
from .list import ListView
from .log_view import LogView
from .markdown_view import MarkdownView
from .menu import MenuBar, MenuPopup
from .message_box import MessageBox, show_message_box
from .progress_bar import ProgressBar
from .radio import RadioGroup
from .scene_view import SceneView
from .scroll_bar import ScrollBar
from .scroll_view import ScrollView
from .splitter import Splitter
from .table_view import TableView
from .tabs import Tabs
from .text_block import TextBlock
from .text_area import TextArea
from .text_edit import TextEdit
from .tree import TreeNode, TreeView

__all__ = [
    "BusyIndicator",
    "Button",
    "Checkbox",
    "ComboBox",
    "Container",
    "DragBar",
    "Drawer",
    "DropDown",
    "ImageView",
    "JsonView",
    "Label",
    "LayoutView",
    "ListView",
    "LogView",
    "MarkdownView",
    "MenuBar",
    "MenuPopup",
    "MessageBox",
    "ProgressBar",
    "RadioGroup",
    "SceneView",
    "ScrollBar",
    "ScrollView",
    "Splitter",
    "TableView",
    "Tabs",
    "TextBlock",
    "TextArea",
    "TextEdit",
    "TreeNode",
    "TreeView",
    "Widget",
    "show_drawer",
    "show_message_box",
    "MultiClickTracker",
]

# SceneFrame left the public API in 1.54: it is what a layer-1 draw gets, and
# layer 1 is internal (puikit.gpu._device).
def _scene_frame():
    from ..background import SceneFrame
    return SceneFrame


from .._deprecation import module_getattr as _module_getattr  # noqa: E402

__getattr__ = _module_getattr("puikit.widgets", {
    "SceneFrame": (_scene_frame, "a render graph (Scene(graph=), SceneView(graph=))", "1.56"),
})
