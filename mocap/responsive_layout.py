"""Resizable workspace: wrapping toolbars, small panel minimums and remembered splitter sizes.

The workspace is three splitters: sidebar | workspace, Movie Clip | 3D Viewport, and editors /
Timeline. A panel can only shrink to its widest toolbar, so editor toolbars use FlowLayout: they look
like ordinary toolbars when they fit and wrap onto more rows when the panel is narrow.
Installation-local layout only (config/local.json); never project data.
"""
from PySide6.QtCore import QRect, QSize, Qt, QTimer
from PySide6.QtWidgets import QLayout, QSizePolicy, QWidget

from .theme import ui_px

LAYOUT_KEY = 'workspace_layout'
DEFAULT_SIZES = {'main': [1120, 260], 'workspace': [650, 150], 'editors': [460, 650]}
WINDOW_MINIMUM = (760, 500)
VIEW_MINIMUM = (160, 120)


class FlowLayout(QLayout):
    """Left-to-right rows that wrap when the width runs out.

    Stretch spacers share the spare width of their own row, and labels with an Ignored horizontal
    policy (status text) shrink into the spare width instead of forcing a wrap, as in QHBoxLayout.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def _gap(self):
        spacing = self.spacing()
        return spacing if spacing >= 0 else ui_px(6)

    def _visible(self):
        return [item for item in self._items if not item.isEmpty() or item.spacerItem() is not None]

    def sizeHint(self):
        """One row with everything side by side."""
        items = [item for item in self._visible() if item.spacerItem() is None]
        margins = self.contentsMargins()
        width = sum(item.sizeHint().width() for item in items) + self._gap() * max(0, len(items) - 1)
        height = max((item.sizeHint().height() for item in items), default=0)
        return QSize(width + margins.left() + margins.right(), height + margins.top() + margins.bottom())

    def minimumSize(self):
        """As narrow as the widest single control; the height follows heightForWidth."""
        margins = self.contentsMargins()
        width = height = 0
        for item in self._visible():
            if item.spacerItem() is not None or self._elastic(item):
                continue
            width = max(width, item.minimumSize().width(), min(item.sizeHint().width(), ui_px(140)))
            height = max(height, item.sizeHint().height())
        return QSize(width + margins.left() + margins.right(), height + margins.top() + margins.bottom())

    @staticmethod
    def _elastic(item):
        widget = item.widget()
        return widget is not None and widget.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Ignored

    def _arrange(self, rect, apply):
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        gap = self._gap()
        rows, row, used = [], [], 0
        for item in self._visible():
            if item.spacerItem() is not None or self._elastic(item):
                row.append(item)  # takes only spare width, so it never forces a wrap
                continue
            width = min(item.sizeHint().width(), area.width())
            if used and used + gap + width > area.width():
                rows.append(row)
                row, used = [], 0
            used += (gap if used else 0) + width
            row.append(item)
        if row:
            rows.append(row)
        y = area.y()
        for row in rows:
            solid = [item for item in row if item.spacerItem() is None and not self._elastic(item)]
            elastic = [item for item in row if self._elastic(item)]
            spacers = [item for item in row if item.spacerItem() is not None]
            widths = {id(item): min(item.sizeHint().width(), area.width()) for item in solid}
            shown = len(solid) + len(elastic)
            spare = area.width() - sum(widths.values()) - gap * max(0, shown - 1)
            for item in elastic:  # status labels first get the room they would like
                widths[id(item)] = max(0, min(item.sizeHint().width(), spare))
                spare -= widths[id(item)]
            share = max(0, spare) // len(spacers) if spacers else 0
            height = max((item.sizeHint().height() for item in solid + elastic), default=0)
            if apply:
                x = area.x()
                for item in row:
                    if item.spacerItem() is not None:
                        x += share
                        continue
                    width = widths[id(item)]
                    item_height = min(height, item.sizeHint().height())
                    item.setGeometry(QRect(x, y + (height - item_height) // 2, width, item_height))
                    x += width + gap
            y += height + gap
        content = y - area.y() - (gap if rows else 0)
        return max(0, content) + margins.top() + margins.bottom()


def make_wrapping(bar):
    """Move a toolbar widget's QHBoxLayout items, in order, into a FlowLayout."""
    old = bar.layout()
    flow = FlowLayout()
    flow.setContentsMargins(old.contentsMargins())
    flow.setSpacing(old.spacing())
    items = []
    while old.count():
        items.append(old.takeAt(0))
    QWidget().setLayout(old)  # detach the emptied layout; the temporary widget deletes it
    for item in items:
        if item.widget() is not None:
            flow.addWidget(item.widget())
        elif item.spacerItem() is not None:
            flow.addItem(item)
    bar.setLayout(flow)
    policy = bar.sizePolicy()
    policy.setVerticalPolicy(QSizePolicy.Policy.Preferred)
    bar.setSizePolicy(policy)
    return flow


def saved_sizes():
    from .local_choices import saved
    value = saved(LAYOUT_KEY)
    return value if isinstance(value, dict) else {}


def apply_sizes(splitters, sizes):
    for name, splitter in splitters.items():
        value = sizes.get(name)
        if (isinstance(value, list) and len(value) == splitter.count()
                and all(isinstance(v, int) and v >= 0 for v in value) and sum(value) > 0):
            splitter.setSizes(value)


def remember_sizes(splitters):
    from .resource_safety import update
    try:
        update({LAYOUT_KEY: {name: [int(v) for v in splitter.sizes()] for name, splitter in splitters.items()}})
    except (OSError, ValueError):
        pass  # layout is a convenience; never interrupt work over it


def make_resizable(w, splitters, bars, views):
    """Apply the responsive layout to the built workspace and restore the remembered panel sizes."""
    for bar in bars:
        make_wrapping(bar)
    for view in views:
        view.setMinimumSize(*VIEW_MINIMUM)
    w.setMinimumSize(*WINDOW_MINIMUM)
    for splitter in splitters.values():
        splitter.setHandleWidth(ui_px(6))
        splitter.setChildrenCollapsible(False)  # a panel dragged to its minimum stays visible
    save = QTimer(w)
    save.setSingleShot(True)
    save.setInterval(400)
    save.timeout.connect(lambda: remember_sizes(splitters))
    for splitter in splitters.values():
        splitter.splitterMoved.connect(lambda *_: save.start())

    def reset():
        apply_sizes(splitters, DEFAULT_SIZES)
        remember_sizes(splitters)
    w.workspace_splitters = splitters
    w.reset_panel_layout = reset
    # After the window has its final size, so proportions restore correctly.
    QTimer.singleShot(0, lambda: apply_sizes(splitters, saved_sizes()))
