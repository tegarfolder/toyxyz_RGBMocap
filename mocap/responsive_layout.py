"""Resizable workspace: wrapping toolbars, small panel minimums and remembered splitter sizes.

The workspace is three splitters: sidebar | workspace, Movie Clip | 3D Viewport, and editors /
Timeline. A panel can only shrink to its widest toolbar, so editor toolbars use FlowLayout: they look
like ordinary toolbars when they fit and wrap onto more rows when the panel is narrow. PanelFitter
keeps those rows visible: in a short window the Timeline scrolls instead of covering the editors.
Installation-local layout only (config/local.json); never project data.
"""
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, QSize, Qt, QTimer
from PySide6.QtWidgets import QFrame, QLayout, QScrollArea, QSizePolicy, QWidget

from .theme import ui_px

LAYOUT_KEY = 'workspace_layout'
DEFAULT_SIZES = {'main': [1120, 260], 'workspace': [650, 150], 'editors': [460, 650]}
WINDOW_MINIMUM = (760, 500)
VIEW_MINIMUM = (230, 90)
TIMELINE_MINIMUM = 72  # ruler and the first tracks; the rest scrolls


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


def height_needed(panel, width=None):
    """Smallest height that shows every toolbar row of a panel at this width (default: its current width)."""
    return panel.layout().totalMinimumHeightForWidth(panel.width() if width is None else width) \
        if panel.layout().hasHeightForWidth() else panel.layout().totalMinimumSize().height()


class PanelFitter(QObject):
    """Keep panel and window minimums in step with how the toolbars currently wrap.

    Qt's splitters ignore height-for-width, so wrapped rows would be cut off. The editors always keep the
    height they need. The Timeline keeps all its tracks while there is room and scrolls when there is not.
    """

    def __init__(self, w, workspace, editors, timeline_panel, timeline, views):
        super().__init__(w)
        self.w, self.workspace, self.editors = w, workspace, editors
        self.timeline_panel, self.timeline, self.views = timeline_panel, timeline, views
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # arrow keys stay with the timeline
        timeline_panel.layout().replaceWidget(timeline, self.scroll)
        timeline_panel.layout().setStretchFactor(self.scroll, 1)
        self.scroll.setWidget(timeline)
        timeline.show()
        self._pending = False
        panels = [editors.widget(i) for i in range(editors.count())]
        for watched in (w.centralWidget(), workspace, editors, *panels, timeline_panel, timeline):
            watched.installEventFilter(self)
        self.fit_later()

    def fit_later(self):
        # A posted event, not a timer: the panels settle in the same pass as the change that moved them.
        if not self._pending:
            self._pending = True
            QCoreApplication.postEvent(self, QEvent(QEvent.Type.User))

    def event(self, event):
        if event.type() == QEvent.Type.User:
            self._pending = False
            self.fit()
            return True
        return super().event(event)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            self.fit_later()
        return False

    @staticmethod
    def _set(widget, height):
        if widget.minimumHeight() != height:
            widget.setMinimumHeight(height)

    def fit(self):
        self._set(self.scroll, ui_px(TIMELINE_MINIMUM))
        view_minimum = QSize(*(ui_px(value) for value in VIEW_MINIMUM))  # follows the UI scale setting
        for view in self.views:
            if view.minimumSize() != view_minimum:
                view.setMinimumSize(view_minimum)
        panels = [self.editors.widget(i) for i in range(self.editors.count())]
        editors = max(height_needed(panel) for panel in panels)
        # The window must also fit the editors at their narrowest, so dragging a divider never cuts rows off.
        narrowest = max(height_needed(panel, max(panel.minimumWidth(), panel.minimumSizeHint().width())) for panel in panels)
        compact = height_needed(self.timeline_panel)
        full = compact - self.scroll.minimumHeight() + max(self.scroll.minimumHeight(), self.timeline.minimumHeight())
        room = self.workspace.height() - self.workspace.handleWidth() - editors
        before = self.editors.minimumHeight(), self.timeline_panel.minimumHeight()
        self._set(self.editors, editors)
        self._set(self.timeline_panel, max(compact, min(full, room)))
        if before != (self.editors.minimumHeight(), self.timeline_panel.minimumHeight()):
            self.workspace.refresh()  # share the height again now, not one layout pass later
        central, main = self.w.centralWidget(), self.workspace.parentWidget()
        layout, margins = central.layout(), central.layout().contentsMargins()
        rows = [layout.itemAt(i) for i in range(layout.count()) if not layout.itemAt(i).isEmpty()]
        # Title row, progress bar, status row, console when open, and the menu bar.
        around = (sum(row.minimumSize().height() for row in rows if row.widget() is not main)
                  + layout.spacing() * (len(rows) - 1) + margins.top() + margins.bottom()
                  + self.w.menuBar().sizeHint().height())
        width = main.minimumSizeHint().width() + margins.left() + margins.right()
        screen = self.w.screen().availableGeometry()
        minimum = QSize(min(screen.width(), max(WINDOW_MINIMUM[0], width)),
                        min(screen.height() - ui_px(40), max(WINDOW_MINIMUM[1],
                            around + max(editors, narrowest) + self.workspace.handleWidth() + compact)))
        if self.w.minimumSize() != minimum:
            self.w.setMinimumSize(minimum)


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
    w.panel_fitter = PanelFitter(w, splitters['workspace'], splitters['editors'], w.timeline_panel, w.slider, views)
    w.reset_panel_layout = reset
    # After the window has its final size, so proportions restore correctly.
    QTimer.singleShot(0, lambda: apply_sizes(splitters, saved_sizes()))
