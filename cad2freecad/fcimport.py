# SPDX-License-Identifier: LGPL-2.1-or-later
"""FreeCAD's File > Open and File > Import."""

import os
import shutil

import FreeCAD as App

from . import install
from .decoder import DecodeError, NoDecoder, decode, find_cadmpeg, workdir
from .report import markdown, summary
from .worker import migrate_into


def open(filename):
    doc = App.newDocument(os.path.splitext(os.path.basename(filename))[0])
    _migrate(filename, doc)
    return doc


def insert(filename, docname):
    doc = App.listDocuments().get(docname) or App.newDocument(docname)
    _migrate(filename, doc)


def _migrate(filename, doc):
    work = workdir()
    try:
        _ensure_decoder()
        got = decode(filename, work)
        report = migrate_into(doc, got["ir"], got["step"], got["losses"], got["states"])
    except (DecodeError, install.InstallError) as e:
        App.Console.PrintError("%s\n" % e)
        _tell("Cannot open %s" % os.path.basename(filename), str(e))
        return
    finally:
        shutil.rmtree(work, ignore_errors=True)
    text = markdown(report, os.path.basename(filename))
    note = doc.addObject("App::TextDocument", "MigrationReport")
    note.Label = "Migration report"
    note.Text = text
    doc.recompute()
    App.Console.PrintMessage(summary(report) + "\n")
    if report["status"] != "verified":
        _tell("Migration report", summary(report) + "\n\nOpen 'Migration report' in the tree for the details.")


def _ensure_decoder():
    """The first time, offer to fetch cadmpeg."""
    try:
        find_cadmpeg()
        return
    except NoDecoder:
        if not App.GuiUp:
            raise
    from PySide import QtCore, QtGui
    yes = QtGui.QMessageBox.Yes
    if QtGui.QMessageBox.question(None, "cad2freecad", install.QUESTION, yes | QtGui.QMessageBox.No) != yes:
        raise NoDecoder()
    QtGui.QApplication.setOverrideCursor(QtCore.Qt.WaitCursor)
    try:
        install.install(lambda done, size: QtGui.QApplication.processEvents())
    finally:
        QtGui.QApplication.restoreOverrideCursor()


def _tell(title, text):
    if App.GuiUp:
        from PySide import QtGui
        QtGui.QMessageBox.warning(None, title, text)
