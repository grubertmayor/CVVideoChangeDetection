"""S10 U2: one widget, two places: the webcam / video-file window and the IP-camera window share their panels.

    panels = PanelMover()
    sidebar.addWidget(panels.slot('detection', action_card))    # the classic place, built as before
    panels.move('detection', detector_tab_layout)                # IP mode: the same widget in its tab
    panels.restore_all()                                         # back to the classic window

A slot is an empty-margin holder at the widget's classic place; it hides while its widget is elsewhere, so the
classic layout looks exactly as before. Moving keeps the widget itself (its signals, state and settings).
"""
from PySide6.QtWidgets import QVBoxLayout, QWidget


class PanelMover:
    def __init__(self):
        self._slots = {}          # name -> (slot, widget)

    def slot(self, name, widget):
        holder = QWidget()
        holder.setObjectName('panelSlot:{}'.format(name))
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(widget)
        self._slots[name] = (holder, widget)
        return holder

    def widget(self, name):
        return self._slots[name][1]

    def move(self, name, layout, stretch=0):
        holder, widget = self._slots[name]
        layout.addWidget(widget, stretch)
        widget.show()
        holder.hide()

    def release(self, name):
        """The caller gives the widget its place (a camera tile): only the empty classic slot hides."""
        self._slots[name][0].hide()

    def restore(self, name):
        holder, widget = self._slots[name]
        if widget.parentWidget() is not holder:
            holder.layout().addWidget(widget)
        holder.show()

    def restore_all(self):
        for name in self._slots:
            self.restore(name)

    def is_moved(self, name):
        holder, widget = self._slots[name]
        return widget.parentWidget() is not holder
