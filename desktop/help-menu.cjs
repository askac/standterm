'use strict';

const { create } = require('./i18n.js');

function helpMenu({ checkForUpdates, openRelease, setAutomatic, setDeveloper, openLogs, showAbout, coreSource = null,
  update = null, automatic = false, developer = false, developerItems = [], logWritable = true, t = create('en').t }) {
  return { id: 'help', label: t('desktop.toolbar.menu_help'), submenu: [
    ...(update ? [{ id: 'update-available', label: t('desktop.update.menu_available', { version: update.desktop }), click: openRelease }] : []),
    { id: 'update-check', label: t('desktop.update.menu_check'), click: checkForUpdates },
    { id: 'update-automatic', label: t('desktop.update.menu_automatic'), type: 'checkbox', checked: automatic,
      click: item => setAutomatic(item.checked) },
    { type: 'separator' },
    { id: 'diagnostics-logs', label: t('desktop.diagnostics.open_logs'), click: openLogs },
    ...(logWritable ? [] : [{ label: t('desktop.diagnostics.log_unwritable'), enabled: false }]),
    { id: 'developer-items', label: t('desktop.menu.developer_items'), type: 'checkbox', checked: developer,
      click: item => setDeveloper(item.checked) },
    ...(coreSource ? [{ id: 'core-source', label: t('desktop.menu.core_source'), click: coreSource }] : []),
    ...developerItems,
    { type: 'separator' },
    { id: 'desktop-about', label: t('desktop.menu.about'), click: showAbout },
  ] };
}

module.exports = { helpMenu };
