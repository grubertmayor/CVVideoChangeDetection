"""Print the generated settings sidebar for every algorithm/tracker pair.

Run headlessly with the project's Python environment:

    python tools/dump_ui_tree.py [--output path/to/dump.txt]

Output format: ``section -> subsection -> label (key) [NEW]``.
Only widgets that are actually visible for the selected algorithm/tracker are
printed.  ``--output`` writes UTF-8 directly instead of relying on console
encoding.
"""

import argparse
import os
import sys

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QLabel, QWidget

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import MainWindow  # noqa: E402


if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass


def effectively_hidden(widget, root):
    current = widget
    while current is not None and current is not root:
        if current.isHidden():
            return True
        current = current.parentWidget()
    return False


def iter_layout(layout):
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item is None:
            continue
        widget = item.widget()
        if widget is not None:
            yield widget
            child_layout = widget.layout()
            if child_layout is not None:
                yield from iter_layout(child_layout)
        child_layout = item.layout()
        if child_layout is not None:
            yield from iter_layout(child_layout)


def render_sidebar(window, algorithm, tracker):
    """Return the visible sidebar as ``section -> subsection -> control`` lines."""
    window.algorithm_combo.setCurrentIndex(
        window.algorithm_combo.findData(algorithm)
    )
    window.settings_values['tracker_type'] = tracker
    window._update_algorithm_controls()

    lines = ['=== algorithm={} tracker={} ==='.format(algorithm, tracker)]
    section = ''
    subsection = ''
    panel = window.params_panel
    for widget in iter_layout(panel.layout()):
        if effectively_hidden(widget, panel):
            continue
        name = widget.objectName()
        if name == 'paramSectionHeading' and isinstance(widget, QLabel):
            section = widget.text()
            subsection = ''
            continue
        if name.startswith('paramSubsection:') and isinstance(widget, QWidget):
            subsection = name.split(':', 1)[1]
            continue
        labels = [
            child
            for child in widget.findChildren(QLabel)
            if child.objectName().startswith('paramLabel:')
        ]
        if not labels:
            continue
        key = labels[0].objectName().split(':', 1)[1]
        badge = ' [NEW]' if any(
            child.objectName() == 'paramBadge:{}'.format(key)
            for child in widget.findChildren(QLabel)
        ) else ''
        lines.append('{} -> {} -> {} ({}){}'.format(
            section, subsection or '-', labels[0].text(), key, badge
        ))
    lines.append('')
    return lines


def dump_sidebar(window, algorithm, tracker):
    """Print one algorithm/tracker sidebar dump (legacy convenience API)."""
    for line in render_sidebar(window, algorithm, tracker):
        print(line)


def collect_lines(window):
    lines = []
    for algorithm in ('mog2', 'gsoc', 'subsense'):
        for tracker in ('simple', 'ocsort'):
            lines.extend(render_sidebar(window, algorithm, tracker))
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', help='write UTF-8 dump to this file')
    args = parser.parse_args(argv)

    application = QApplication.instance() or QApplication([])
    window = MainWindow(None, None)
    try:
        payload = '\n'.join(collect_lines(window)) + '\n'
    finally:
        window.close()
        application.processEvents()

    if args.output:
        with open(args.output, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(payload)
    else:
        sys.stdout.write(payload)


if __name__ == '__main__':
    main()
