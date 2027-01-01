'use strict'

let state = null
let shown = ''            // zuletzt gezeichneter Stand, damit Eingaben nicht verloren gehen
let filter = 'all'
let search = ''
let backups = null        // Liste der vorhandenen Backups, null = noch nicht geladen
let backupsFor            // Stand, zu dem sie gehört
const root = document.getElementById('app')

// ---------------------------------------------------------------- Helfer
function h(tag, props = {}, ...children) {
  const el = document.createElement(tag)
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value)
    else if (key === 'class') el.className = value
    else if (key === 'value') el.value = value
    else if (key === 'checked') el.checked = value
    else el.setAttribute(key, value === true ? '' : value)
  }
  el.append(...children.flat(3).filter(c => c !== null && c !== undefined && c !== false && c !== ''))
  return el
}

function toast(text, level = '') {
  const el = h('div', { class: `toast ${level}` }, text)
  document.getElementById('toasts').append(el)
  setTimeout(() => el.remove(), level === 'crit' ? 9000 : 4000)
}

async function api(path, data) {
  let response
  try {
    response = await fetch(`/api/${path}`, data === undefined ? {} : data instanceof File ? {
      method: 'POST', headers: { 'Content-Type': 'application/vnd.android.package-archive' }, body: data,
    } : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    })
  } catch {
    throw new Error('Der App-Manager ist nicht erreichbar')
  }
  const body = await response.json().catch(() => ({}))
  if (response.status === 401 && path !== 'login') { state = null; showLogin() }
  if (!response.ok) throw new Error(body.error || `Fehler ${response.status}`)
  return body
}

// Führt eine Aktion aus, sperrt den Knopf so lange und meldet Fehler.
async function act(button, action, done) {
  if (button) button.disabled = true
  try {
    await action()
    if (done) toast(done)
    return true
  } catch (error) {
    toast(error.message, 'crit')
    return false
  } finally {
    if (button) button.disabled = false
  }
}

function button(label, action, cls = '', done = '') {
  return h('button', { type: 'button', class: cls, onclick: e => act(e.currentTarget, action, done) }, label)
}

function when(seconds) {
  if (!seconds) return 'noch nie'
  const date = new Date(seconds * 1000)
  const time = date.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
  const days = Math.round((new Date(date).setHours(0, 0, 0, 0) - new Date().setHours(0, 0, 0, 0)) / 864e5)
  const names = { '-1': 'gestern', 0: 'heute', 1: 'morgen' }
  return `${names[days] || date.toLocaleDateString('de-DE', { day: '2-digit', month: '2-digit', year: 'numeric' })}, ${time}`
}

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`
const field = (label, input, hint) => h('label', {}, label, input, hint && h('span', { class: 'hint' }, hint))
const check = (label, input) => h('label', { class: 'check' }, input, h('span', {}, label))

function dialog(title, content, submitLabel, submit) {
  const send = h('button', { class: 'primary' }, submitLabel)
  const box = h('dialog', { 'aria-label': title },
    h('form', {
      onsubmit: async e => {
        e.preventDefault()
        const data = Object.fromEntries(new FormData(e.target))
        if (await act(send, () => submit(data))) box.close()
      },
    }, h('h2', {}, title), content, h('div', { class: 'actions' },
      h('button', { type: 'button', class: 'plain', onclick: () => box.close() }, 'Abbrechen'), send)))
  box.addEventListener('close', () => box.remove())
  document.body.append(box)
  box.showModal()
}

// ---------------------------------------------------------------- Aktionen
async function run(data) {
  await api('run', data)
  await refresh()
}

async function save(changes) {
  state = await api('settings', changes)
  // In den Einstellungen stehen evtl. noch ungespeicherte Eingaben in anderen Blöcken.
  if (location.hash !== '#/einstellungen') draw()
}

function deviceDialog(device) {
  dialog(device ? 'Gerät bearbeiten' : 'Gerät hinzufügen', [
    field('Name', h('input', { name: 'name', value: device?.name, required: true, maxlength: 60, placeholder: 'z. B. Handy' })),
    field('IP-Adresse', h('input', { name: 'address', value: device?.address, required: true, placeholder: '192.168.1.50' }),
      'Ohne Portangabe gilt 5555. Der feste Port muss am Gerät schon eingerichtet sein.'),
  ], 'Speichern', data => save({
    devices: device
      ? state.settings.devices.map(d => d.id === device.id ? { ...d, ...data } : d)
      : [...state.settings.devices, data],
  }))
}

function pairDialog() {
  const input = (name, props) => h('input', { name, required: true, ...props })
  const number = { inputmode: 'numeric', autocomplete: 'off' }
  dialog('Neues Gerät koppeln', [
    h('ol', {},
      h('li', {}, 'Am Gerät in den Entwickleroptionen "USB-Debugging", "Rooted debugging" und "Debugging über WLAN" einschalten.'),
      h('li', {}, '"Debugging über WLAN" antippen. Dort stehen IP-Adresse und Verbindungsport.'),
      h('li', {}, '"Gerät mit Kopplungscode koppeln" antippen. Dort stehen Code und Kopplungsport. Das Fenster offen lassen.')),
    field('Name', input('name', { maxlength: 60, placeholder: 'z. B. Handy' })),
    h('div', { class: 'fields' },
      field('IP-Adresse', input('host', { placeholder: '192.168.1.50' })),
      field('Verbindungsport', input('connect_port', number)),
      field('Kopplungscode', input('code', number)),
      field('Kopplungsport', input('pair_port', number))),
    h('p', { class: 'hint' }, 'Der App-Manager setzt den festen Port 5555 und startet das Gerät neu. Danach können "Rooted debugging" und "Debugging über WLAN" wieder aus. Beim ersten Zugriff am Gerät "Immer zulassen" bestätigen.'),
  ], 'Koppeln und neu starten', async data => {
    state = await api('pair', data)
    draw()
    toast('Gekoppelt. Das Gerät startet neu und danach kann geprüft werden.')
  })
}

function ticketDialog(short = '', details = '') {
  dialog('Ticket im Cockpit anlegen', [
    field('Betreff', h('input', { name: 'short', value: short, required: true, maxlength: 160 })),
    field('Beschreibung', h('textarea', { name: 'details', rows: 7, maxlength: 8000, value: details })),
    field('Wichtigkeit', h('select', { name: 'priority', value: 'normal' },
      h('option', { value: 'low' }, 'nicht wichtig'), h('option', { value: 'normal', selected: true }, 'wichtig'),
      h('option', { value: 'high' }, 'sehr wichtig'))),
  ], 'Ticket anlegen', async data => {
    const { ticket } = await api('tickets', data)
    toast(`Ticket #${ticket} angelegt`)
    await refresh()
  })
}

// ---------------------------------------------------------------- Ansichten
const STATUS = {
  update: ['Update verfügbar', 'info'], rejected: ['Abgelehnt', 'warn'], error: ['Fehler', 'crit'],
  uncovered: ['Ohne Quelle', ''], excluded: ['Ausgenommen', ''], current: ['Aktuell', ''],
}
const ORDER = Object.keys(STATUS)
const count = (apps, ...statuses) => apps.filter(a => statuses.includes(a.status)).length

function statusLine() {
  if (state.busy) return `${state.busy} …`
  const mode = state.settings.auto_update ? 'Nächstes Update' : 'Nächste Prüfung'
  return `${mode}: ${when(state.next_run)}${state.retry_at ? `. Offene Geräte erneut: ${when(state.retry_at)}` : ''}`
}

function summary(info) {
  if (!info.checked) return h('span', {}, 'Noch nicht geprüft')
  if (!info.online) return h('span', { class: 'warn' }, 'Nicht erreichbar')
  const apps = info.apps || []
  const updates = count(apps, 'update')
  const problems = count(apps, 'rejected', 'error')
  return [
    problems > 0 && h('div', { class: 'warn' }, plural(problems, 'Problem', 'Probleme')),
    updates > 0 && h('div', { class: 'info' }, plural(updates, 'Update', 'Updates')),
    !updates && !problems && h('div', {}, 'Aktuell'),
  ]
}

function viewDevices() {
  const devices = state.settings.devices
  const broken = Object.entries(state.sources).filter(([, s]) => s.error)
  return [
    h('div', { class: 'bar' },
      h('div', { class: 'grow' }, h('h1', {}, 'Geräte'), h('p', { class: 'sub' }, statusLine())),
      devices.length > 0 && [
        button('Jetzt prüfen', () => run({})),
        button('Alle aktualisieren', () => run({ install: true }), 'primary'),
      ]),
    broken.map(([url, s]) => h('p', { class: 'crit' }, `${url} ist nicht lesbar: ${s.error}`)),
    h('div', { class: 'rows' }, devices.length
      ? devices.map(d => {
        const info = state.devices[d.id] || {}
        return h('a', { class: 'row', href: `#/geraet/${d.id}` },
          h('div', { class: 'main' }, h('div', { class: 'title' }, d.name),
            h('div', { class: 'sub' }, info.online === false
              ? `${info.error}. Zuletzt erreicht: ${when(info.last_seen)}`
              : `${plural((info.apps || []).length, 'App', 'Apps')}, geprüft: ${when(info.checked)}`)),
          h('div', { class: 'side' }, summary(info)))
      })
      : h('div', { class: 'empty' }, h('p', {}, 'Noch kein Gerät eingerichtet.'))),
    h('div', { class: 'bar' },
      button('Neues Gerät koppeln', pairDialog, devices.length ? '' : 'primary'),
      button('Mit IP-Adresse hinzufügen', () => deviceDialog(), 'plain')),
  ]
}

function appRow(device, app) {
  const [label, cls] = STATUS[app.status]
  const version = (name, code) => name || `Build ${code}`
  const versions = version(app.installed_name, app.installed)
    + (app.available ? ` → ${version(app.available_name, app.available)}` : '')
  const excluded = app.status === 'excluded'
  const ticket = state.devices[device.id].tickets?.apps[app.package]
  const exclude = excluded
    ? state.settings.exclude.filter(p => p !== app.package) : [...state.settings.exclude, app.package]
  return h('div', { class: 'row' },
    h('div', { class: 'main' },
      h('div', { class: 'title' }, app.name || app.package),
      h('div', { class: 'sub' }, app.name ? `${app.package}, ${versions}` : versions),
      app.message && h('div', { class: 'sub' }, app.message)),
    h('div', { class: `side ${cls}` }, label, ticket && h('div', { class: 'sub' }, `Ticket #${ticket}`)),
    app.status === 'update' && button('Aktualisieren', () => run({ device: device.id, packages: [app.package], install: true })),
    app.status === 'rejected' && button('Erneut versuchen', () => run({ device: device.id, packages: [app.package], install: true })),
    !ticket && ['rejected', 'error'].includes(app.status) && state.settings.tickets.has_key && button('Ticket', () =>
      ticketDialog(`${device.name}: ${app.name || app.package}`, `Gerät: ${device.name} (${device.address})\nApp: ${app.package}\nInstalliert: ${version(app.installed_name, app.installed)}\n\n${app.message}`), 'plain'),
    app.status !== 'uncovered' && button(excluded ? 'Wieder aktualisieren' : 'Ausnehmen', () => save({ exclude }), 'plain'))
}

function viewDevice(id) {
  const device = state.settings.devices.find(d => d.id === id)
  if (!device) return [h('p', {}, 'Dieses Gerät gibt es nicht mehr.'), h('a', { href: '#/', class: 'back' }, 'Zu den Geräten')]
  const info = state.devices[id] || {}
  const apps = [...(info.apps || [])].sort((a, b) =>
    ORDER.indexOf(a.status) - ORDER.indexOf(b.status) || (a.name || a.package).localeCompare(b.name || b.package, 'de'))
  const filters = [['all', 'Alle', apps.length], ['update', 'Updates', count(apps, 'update')],
    ['problem', 'Probleme', count(apps, 'rejected', 'error')], ['uncovered', 'Ohne Quelle', count(apps, 'uncovered')]]
  const match = a => (filter === 'all' || a.status === filter || (filter === 'problem' && ['rejected', 'error'].includes(a.status)))
    && `${a.name} ${a.package}`.toLowerCase().includes(search.toLowerCase())
  const list = h('div', { class: 'rows' })
  const fill = () => {
    const visible = apps.filter(match)
    list.replaceChildren(...(visible.length ? visible.map(a => appRow(device, a)) : [h('div', { class: 'empty' }, apps.length ? 'Keine passende App.' : 'Noch keine Apps eingelesen.')]))
  }
  fill()
  return [
    h('a', { href: '#/', class: 'back' }, 'Alle Geräte'),
    h('div', { class: 'bar' },
      h('div', { class: 'grow' }, h('h1', {}, device.name),
        h('p', { class: 'sub' }, state.busy ? statusLine() : `${device.address}, geprüft: ${when(info.checked)}`)),
      button('Prüfen', () => run({ device: id })),
      button('Aktualisieren', () => run({ device: id, install: true }), 'primary')),
    info.online === false && h('p', { class: 'warn' }, `Nicht erreichbar: ${info.error}. Zuletzt erreicht: ${when(info.last_seen)}`),
    h('div', { class: 'bar' },
      h('div', { class: 'filters' }, filters.map(([key, label, n]) => h('button', {
        type: 'button', class: 'plain', 'aria-pressed': String(filter === key), onclick: () => { filter = key; draw() },
      }, `${label} ${n}`))),
      h('div', { class: 'grow' }, h('input', {
        type: 'search', id: 'search', placeholder: 'App suchen', 'aria-label': 'App suchen', value: search, oninput: e => { search = e.target.value; fill() },
      }))),
    list,
    h('div', { class: 'bar' },
      button('Bearbeiten', () => deviceDialog(device), 'plain'),
      state.settings.tickets.has_key && button('Ticket anlegen', () => ticketDialog(`${device.name}: `, `Gerät: ${device.name} (${device.address})\n\n`), 'plain'),
      button('Entfernen', async () => {
        if (!confirm(`${device.name} aus dem App-Manager entfernen? Am Gerät ändert sich nichts.`)) return
        await save({ devices: state.settings.devices.filter(d => d.id !== id) })
        location.hash = '#/'
      }, 'plain danger')),
  ]
}

const fileSize = bytes => bytes < 1e5 ? `${Math.ceil(bytes / 1024)} KB` : `${(bytes / 1048576).toLocaleString('de-DE', { maximumFractionDigits: 1 })} MB`

async function upload(files) {
  for (const file of files) {
    toast(`${file.name} wird hochgeladen`)
    state = await api('repo/upload', file)
    toast(`${file.name} aufgenommen`)
  }
  draw()
}

async function copyText(text) {
  // navigator.clipboard gibt es nur über HTTPS.
  if (navigator.clipboard) return navigator.clipboard.writeText(text)
  const area = h('textarea', { value: text })
  document.body.append(area)
  area.select()
  const copied = document.execCommand('copy')
  area.remove()
  if (!copied) throw new Error('Kopieren nicht möglich, bitte den Text markieren')
}

function repoAccess() {
  const config = state.settings.repo
  const settings = h('a', { class: 'link', href: '#/einstellungen' }, 'Einstellungen öffnen')
  if (!config.enabled) return h('div', { class: 'card' }, h('p', {}, 'Die Paketquelle ist abgeschaltet.'), settings)
  if (!config.url) {
    return h('div', { class: 'card' },
      h('p', {}, 'Trage in den Einstellungen die HTTPS-Adresse ein, unter der die Handys den App-Manager erreichen. Danach erscheinen hier Link und QR-Code für die F-Droid-App.'), settings)
  }
  return h('div', { class: 'card access' },
    h('img', { src: `/api/repo/qr.svg?${encodeURIComponent(config.url + config.password)}`, alt: 'QR-Code zum Hinzufügen der Paketquelle', width: 168, height: 168 }),
    h('div', { class: 'stack' },
      h('h2', {}, 'In F-Droid hinzufügen'),
      h('p', { class: 'sub' }, 'QR-Code mit dem Handy scannen oder den Link in F-Droid unter Einstellungen > Paketquellen einfügen.'),
      h('code', {}, state.repo.link),
      !config.url.startsWith('https:') && h('p', { class: 'warn' }, 'Die F-Droid-App verweigert Adressen ohne HTTPS.'),
      config.password && h('p', { class: 'hint' }, 'Link und QR-Code enthalten das Passwort der Paketquelle.'),
      h('div', { class: 'bar' },
        button('Link kopieren', () => copyText(state.repo.link), '', 'Link kopiert'),
        h('a', { class: 'link', href: state.repo.app_link }, 'Auf diesem Gerät in F-Droid öffnen'))))
}

function viewRepo() {
  const input = h('input', { type: 'file', accept: '.apk,application/vnd.android.package-archive', multiple: true, hidden: true })
  const pick = h('button', { type: 'button', class: 'primary', onclick: () => input.click() }, 'APK hochladen')
  input.addEventListener('change', () => act(pick, () => upload([...input.files])))
  const version = (app, v) => h('div', { class: 'row' },
    h('div', { class: 'main' },
      h('div', {}, v.version),
      h('div', { class: 'sub' }, [`Build ${v.code}`, v.abis.length && v.abis.join(', '), fileSize(v.size), when(v.added)].filter(Boolean).join(', '))),
    h('div', { class: 'side' }, v.source === 'github' ? `GitHub: ${v.origin}` : 'Hochgeladen'),
    v.source === 'upload' && button('Löschen', async () => {
      if (!confirm(`${v.name} ${v.version} aus der Paketquelle löschen? Installierte Apps bleiben auf den Geräten.`)) return
      state = await api('repo/delete', { sha256: v.sha256 })
      draw()
    }, 'plain danger'))
  return [
    h('div', { class: 'bar' },
      h('div', { class: 'grow' }, h('h1', {}, 'Paketquelle'),
        h('p', { class: 'sub' }, state.busy ? statusLine() : 'Eigene Apps für F-Droid und für die Updates per ADB')),
      input, pick),
    repoAccess(),
    state.repo.apps.length
      ? state.repo.apps.map(app => h('section', { class: 'rows' },
        h('div', { class: 'row head' },
          app.icon && h('img', { src: `/fdroid/repo/${app.icon}`, alt: '', width: 36, height: 36 }),
          h('div', { class: 'main' }, h('div', { class: 'title' }, app.name), h('div', { class: 'sub' }, app.package))),
        app.versions.map(v => version(app, v))))
      : h('div', { class: 'rows' }, h('div', { class: 'empty' }, 'Noch keine Apps. Lade eine APK hoch oder trage in den Einstellungen Apps aus GitHub-Releases ein.')),
  ]
}

const TARGETS = { local: 'Lokaler Ordner', sftp: 'SFTP' }

function backupDate(name) {
  const [, y, mo, d, h1, m] = name.match(/_(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)/)
  return `${d}.${mo}.${y}, ${h1}:${m}`
}

async function loadBackups() {
  backupsFor = state.backup.last_run
  try {
    backups = await api('backup/list', {})
  } catch (error) {
    backups = { local: { files: [], error: error.message } }
  }
  if (location.hash === '#/backup') draw()
}

function restoreDialog(target, file) {
  const encrypted = file.name.endsWith('.enc')
  dialog('Backup wiederherstellen', [
    h('p', {}, `Backup vom ${backupDate(file.name)} einspielen? Einstellungen, Paketquelle und alle Schlüssel werden ersetzt, auch das Anmeldepasswort. Der App-Manager startet dabei neu.`),
    encrypted && field('Backup-Passwort', h('input', { name: 'password', type: 'password', autocomplete: 'off' }),
      state.settings.backup.has_password ? 'Leer lassen, um das gespeicherte zu verwenden.' : ''),
  ], 'Wiederherstellen', async data => {
    await api('backup/restore', { target, name: file.name, password: data.password })
    toast('Backup geladen, der App-Manager startet neu')
    backups = null
    setTimeout(() => location.reload(), 9000)
  })
}

function viewBackup() {
  const config = state.settings.backup
  const info = state.backup
  const active = Object.keys(TARGETS).filter(k => config[k].enabled)
  if (active.length && (backups === null || backupsFor !== info.last_run) && !state.busy) loadBackups()
  return [
    h('div', { class: 'bar' },
      h('div', { class: 'grow' }, h('h1', {}, 'Backup'),
        h('p', { class: 'sub' }, state.busy ? statusLine()
          : `Letztes erfolgreiches Backup: ${when(info.last_success)}. ${config.enabled ? `Nächstes: ${when(state.next_backup)}` : 'Automatisches Backup ist aus.'}`)),
      active.length > 0 && button('Jetzt sichern', async () => { await api('backup/run', {}); await refresh() }, 'primary')),
    info.error && h('p', { class: 'crit' }, `Letzter Versuch fehlgeschlagen: ${info.error}`),
    !config.encrypt && config.sftp.enabled && h('p', { class: 'warn' }, 'Die Backups liegen unverschlüsselt auf dem SFTP-Server. Sie enthalten Passwörter und den ADB-Schlüssel deiner Geräte.'),
    active.map(kind => {
      const list = backups?.[kind]
      return h('section', { class: 'rows' },
        h('div', { class: 'row head' }, h('div', { class: 'main' }, h('div', { class: 'title' }, TARGETS[kind]))),
        list?.error && h('div', { class: 'empty crit' }, list.error),
        list && !list.error && !list.files.length && h('div', { class: 'empty' }, 'Noch kein Backup.'),
        !list && h('div', { class: 'empty' }, 'Wird geladen …'),
        list?.files.map(file => h('div', { class: 'row' },
          h('div', { class: 'main' }, h('div', {}, backupDate(file.name)),
            h('div', { class: 'sub' }, `${fileSize(file.size)}${file.name.endsWith('.enc') ? ', verschlüsselt' : ''}`)),
          button('Wiederherstellen', () => restoreDialog(kind, file), 'plain'))))
    }),
    h('div', { class: 'bar' }, h('a', { class: 'link', href: '#/einstellungen' }, 'Ziele und Zeitplan einstellen')),
  ]
}

function viewLog() {
  const names = { ok: 'ok', warn: 'warn', error: 'crit' }
  return [
    h('h1', {}, 'Protokoll'),
    h('div', { class: 'rows' }, state.events.length
      ? state.events.map(e => h('div', { class: 'row' },
        h('div', { class: 'main' }, h('div', { class: names[e.level] || '' }, e.text), e.device && h('div', { class: 'sub' }, e.device)),
        h('time', {}, when(e.time))))
      : h('div', { class: 'empty' }, 'Noch keine Einträge.')),
  ]
}

function viewSettings() {
  const s = state.settings
  const lines = text => text.split('\n').map(l => l.trim()).filter(Boolean)
  const form = (title, content, collect, extra) => h('form', {
    class: 'card',
    onsubmit: e => {
      e.preventDefault()
      act(e.submitter, async () => {
        await save(collect(e.target.elements))
        for (const secret of [key, sftp.password, backupPassword]) if (e.target.contains(secret)) secret.value = ''
        hints()
        key.placeholder = keyHint()
      }, 'Gespeichert')
    },
  }, h('h2', {}, title), content, h('div', { class: 'bar' }, h('button', { class: 'primary' }, 'Speichern'), extra))

  const githubText = s.github.map(g => [g.package, g.repo, g.asset, g.prerelease && 'vorab'].filter(Boolean).join(' ')).join('\n')
  const parseGithub = text => lines(text).map(line => {
    const parts = line.split(/\s+/)
    const prerelease = parts.length > 2 && parts.at(-1) === 'vorab'
    if (prerelease) parts.pop()
    return { package: parts[0], repo: parts[1], asset: parts.slice(2).join(' '), prerelease }
  })
  const url = h('input', { name: 'url', type: 'url', value: s.tickets.url, placeholder: 'https://cockpit.example.de' })
  const keyHint = () => state.settings.tickets.has_key ? 'gespeichert, zum Ändern neu eingeben' : 'itw_…'
  const key = h('input', { name: 'key', type: 'password', autocomplete: 'new-password', placeholder: keyHint() })

  const b = s.backup
  const sftp = {
    host: h('input', { name: 'host', value: b.sftp.host, placeholder: 'nas.example.de' }),
    port: h('input', { name: 'port', type: 'number', min: 1, max: 65535, value: b.sftp.port }),
    user: h('input', { name: 'user', value: b.sftp.user, autocomplete: 'off' }),
    password: h('input', { name: 'sftp_password', type: 'password', autocomplete: 'new-password' }),
    path: h('input', { name: 'path', value: b.sftp.path, placeholder: 'app-manager' }),
  }
  const sftpValues = () => Object.fromEntries(Object.entries(sftp).map(([k, el]) => [k, el.value]))
  const backupPassword = h('input', { name: 'password', type: 'password', autocomplete: 'new-password' })
  const hints = () => {
    const now = state.settings.backup
    sftp.password.placeholder = now.sftp.has_password ? 'gespeichert' : 'leer = nur SSH-Schlüssel'
    backupPassword.placeholder = now.has_password ? 'gespeichert' : 'mindestens 12 Zeichen'
  }
  hints()

  return [
    h('h1', {}, 'Einstellungen'),
    form('Updates', [
      check('Updates automatisch installieren', h('input', { type: 'checkbox', name: 'auto', checked: s.auto_update })),
      h('div', { class: 'fields' },
        field('Täglich um', h('input', { type: 'time', name: 'schedule', value: s.schedule, required: true })),
        field('Nicht erreichbare Geräte erneut nach (Minuten)', h('input', { type: 'number', name: 'retry', min: 1, max: 1440, value: s.retry_minutes, required: true }))),
      h('p', { class: 'hint' }, 'Ohne automatische Installation wird zur eingestellten Zeit nur geprüft.'),
    ], f => ({ auto_update: f.auto.checked, schedule: f.schedule.value, retry_minutes: f.retry.value })),

    form('Tickets im Cockpit', [
      check('Bei Problemen automatisch ein Ticket anlegen', h('input', { type: 'checkbox', name: 'enabled', checked: s.tickets.enabled })),
      h('div', { class: 'fields' }, field('Adresse des Cockpits', url), field('API-Key', key)),
      h('p', { class: 'hint' }, 'Der Key entsteht im Cockpit unter "API & Widgets", Abschnitt "Website-Ticket-APIs". Name und Kunde der API stehen dann am Ticket.'),
      h('div', { class: 'fields' }, field('Gerät nicht erreichbar seit (Tage, 0 = nie)', h('input', { type: 'number', name: 'days', min: 0, max: 365, value: s.tickets.offline_days, required: true }))),
      check('Auch wenn Android ein Update ablehnt', h('input', { type: 'checkbox', name: 'rejected', checked: s.tickets.on_rejected })),
      check('Auch wenn ein Backup fehlschlägt', h('input', { type: 'checkbox', name: 'backup', checked: s.tickets.on_backup })),
    ], f => ({ tickets: { enabled: f.enabled.checked, url: f.url.value, key: f.key.value, offline_days: f.days.value, on_rejected: f.rejected.checked, on_backup: f.backup.checked } }),
    button('Verbindung prüfen', () => api('tickets/test', { url: url.value, key: key.value }), '', 'Adresse und API-Key stimmen')),

    form('Backup', [
      check('Automatisch sichern', h('input', { type: 'checkbox', name: 'enabled', checked: b.enabled })),
      h('div', { class: 'fields' },
        field('Täglich um', h('input', { type: 'time', name: 'schedule', value: b.schedule, required: true })),
        field('Backups je Ziel behalten', h('input', { type: 'number', name: 'keep', min: 1, max: 1000, value: b.keep, required: true }))),
      check('Verschlüsseln', h('input', { type: 'checkbox', name: 'encrypt', checked: b.encrypt })),
      field('Backup-Passwort', backupPassword, 'Getrennt aufbewahren: Ohne dieses Passwort sind verschlüsselte Backups verloren.'),
      check('In den lokalen Ordner sichern', h('input', { type: 'checkbox', name: 'local', checked: b.local.enabled })),
      check('Per SFTP sichern', h('input', { type: 'checkbox', name: 'sftp', checked: b.sftp.enabled })),
      h('div', { class: 'fields' }, field('Server', sftp.host), field('Port', sftp.port), field('Benutzer', sftp.user),
        field('Passwort', sftp.password), field('Ordner', sftp.path)),
      h('div', { class: 'stack' }, h('p', { class: 'hint' }, 'Statt eines Passworts geht auch dieser SSH-Schlüssel, einzutragen auf dem Server in authorized_keys:'),
        h('code', {}, state.ssh_key)),
      state.sftp_host_key && h('p', { class: 'hint' }, `Gespeicherter Host-Key: ${state.sftp_host_key}`),
    ], f => ({ backup: {
      enabled: f.enabled.checked, schedule: f.schedule.value, keep: f.keep.value, encrypt: f.encrypt.checked,
      password: backupPassword.value, local: { enabled: f.local.checked }, sftp: { enabled: f.sftp.checked, ...sftpValues() },
    } }), [
      button('SFTP prüfen', async () => {
        const { host_key } = await api('backup/test', sftpValues())
        toast(`SFTP funktioniert. Host-Key des Servers: ${host_key}`)
      }),
      button('Host-Key zurücksetzen', async () => {
        if (confirm('Gespeicherten Host-Key vergessen? Nur sinnvoll, wenn der Server absichtlich neu aufgesetzt wurde.')) {
          await api('backup/forget-host', sftpValues())
          toast('Host-Key vergessen')
        }
      }, 'plain'),
    ]),

    form('Quellen', [
      field('F-Droid-Repos, eines pro Zeile', h('textarea', { name: 'repos', value: s.repos.join('\n') })),
      field('Apps aus GitHub-Releases, eine pro Zeile', h('textarea', { name: 'github', value: githubText, placeholder: 'org.example.app besitzer/projekt' }),
        'Paketname, Leerzeichen, besitzer/projekt. Optional danach ein Dateifilter (Regex) und "vorab" für Vorabversionen.'),
    ], f => ({ repos: lines(f.repos.value), github: parseGithub(f.github.value) })),

    form('Eigene Paketquelle', [
      check('Als F-Droid-Paketquelle bereitstellen', h('input', { type: 'checkbox', name: 'enabled', checked: s.repo.enabled })),
      check('Apps aus GitHub-Releases aufnehmen', h('input', { type: 'checkbox', name: 'mirror', checked: s.repo.github })),
      h('div', { class: 'fields' },
        field('Öffentliche Adresse', h('input', { name: 'url', type: 'url', value: s.repo.url, placeholder: 'https://apps.example.de' })),
        field('Name in F-Droid', h('input', { name: 'name', value: s.repo.name, maxlength: 60 })),
        field('Passwort (leer = ohne)', h('input', { name: 'password', value: s.repo.password, autocomplete: 'off', maxlength: 64 }))),
      h('p', { class: 'hint' }, 'F-Droid verlangt HTTPS. Im Reverse Proxy genügt es, den Pfad /fdroid/repo/ weiterzuleiten. Nach einer Änderung des Passworts müssen die Handys die Quelle neu hinzufügen.'),
    ], f => ({ repo: { enabled: f.enabled.checked, github: f.mirror.checked, url: f.url.value, name: f.name.value, password: f.password.value } })),

    form('Ausnahmen', h('div', { class: 'fields' },
      field('Nie aktualisieren (alle Geräte)', h('textarea', { name: 'exclude', value: s.exclude.join('\n'), placeholder: 'Paketname pro Zeile' })),
      field('System-Apps, die auch aktualisiert werden', h('textarea', { name: 'include', value: s.include.join('\n'), placeholder: 'Paketname pro Zeile' }))),
    f => ({ exclude: lines(f.exclude.value), include: lines(f.include.value) })),
  ]
}

// ---------------------------------------------------------------- Rahmen
function showLogin() {
  shown = ''
  document.querySelectorAll('dialog').forEach(d => d.close())
  if (root.querySelector('.login')) return
  const send = h('button', { class: 'primary' }, 'Anmelden')
  root.replaceChildren(h('div', { class: 'login' }, h('form', {
    class: 'card',
    onsubmit: e => {
      e.preventDefault()
      act(send, async () => { await api('login', { password: e.target.elements.password.value }); await refresh() })
    },
  }, h('h1', {}, 'App-Manager'),
  field('Passwort', h('input', { type: 'password', name: 'password', required: true, autofocus: true, autocomplete: 'current-password' })), send)))
}

function draw() {
  if (!state) return
  const [, page, id] = location.hash.split('/')
  const views = { geraet: () => viewDevice(id), paketquelle: viewRepo, backup: viewBackup, protokoll: viewLog, einstellungen: viewSettings }
  const link = (href, label, current) => h('a', { href, 'aria-current': current && 'page' }, label)
  const focus = document.activeElement?.id === 'search' && document.activeElement.selectionStart
  root.replaceChildren(
    h('header', {}, h('div', {}, h('a', { class: 'brand', href: '#/' }, 'App-Manager'),
      h('nav', {}, link('#/', 'Geräte', !page || page === 'geraet'), link('#/paketquelle', 'Paketquelle', page === 'paketquelle'),
        link('#/backup', 'Backup', page === 'backup'),
        link('#/protokoll', 'Protokoll', page === 'protokoll'),
        link('#/einstellungen', 'Einstellungen', page === 'einstellungen')),
      button('Abmelden', async () => { await api('logout', {}); state = null; showLogin() }, 'plain'))),
    h('main', {}, (views[page] || viewDevices)()))
  if (typeof focus === 'number') {
    const input = document.getElementById('search')
    input?.focus()
    input?.setSelectionRange(focus, focus)
  }
  shown = JSON.stringify(state)
}

async function refresh() {
  state = await api('state')
  // Im Formular nicht neu zeichnen, sonst gehen ungespeicherte Eingaben verloren.
  const editing = location.hash === '#/einstellungen' && root.querySelector('main')
  if (!editing && JSON.stringify(state) !== shown) draw()
}

async function poll() {
  if (!document.hidden && !root.querySelector('.login')) await refresh().catch(() => {})
  setTimeout(poll, state?.busy || state?.queued ? 2000 : 10000)
}

window.addEventListener('hashchange', () => { filter = 'all'; search = ''; backups = null; draw(); scrollTo(0, 0) })
poll()
