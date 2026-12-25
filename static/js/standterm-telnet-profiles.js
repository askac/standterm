// Browser-local Telnet profiles and history. Telnet has no saved credentials.
(function(root, factory) {
    if (typeof module === 'object' && module.exports) module.exports = factory(require('./standterm-ssh-routes.js'));
    else root.StandTermTelnetProfiles = factory(root.StandTermSshRoutes);
})(typeof self === 'object' ? self : this, function(SshRoutes) {
    'use strict';
    const { agentSettings } = SshRoutes;
    const PROFILES_KEY = 'standterm.telnetProfiles.v1';
    const HISTORY_KEY = 'standterm.telnetHistory.v1';
    const NAME_MAX_LENGTH = 64;
    const HISTORY_LIMIT = 6;
    const ENCODINGS = ['utf-8', 'big5', 'latin-1'];
    // Keep values in step with TELNET_OPTIONS in terminal_backends/telnet.py. The first is the default.
    const OPTIONS = {
        terminalType: { field: 'terminal_type', values: ['xterm-256color', 'xterm', 'vt220', 'vt100', 'ansi'] },
        enterKey: { field: 'enter_key', values: ['auto', 'cr', 'cr-nul', 'lf'] },
        backspace: { field: 'backspace', values: ['del', 'bs'] },
        localEcho: { field: 'local_echo', values: ['off', 'auto'] },
        negotiation: { field: 'negotiation', values: ['active', 'passive'] },
        keepalive: { field: 'keepalive', values: ['0', '30', '60', '300'] }
    };

    // Options missing from profiles saved by earlier versions use their defaults.
    function normalizeTarget(value) {
        if (!value || typeof value !== 'object') return null;
        const { host, encoding = 'utf-8', networkOrigin = 'core' } = value;
        const port = String(value.port ?? '').trim();
        if (typeof host !== 'string' || !host || host.length > 255 || /[\u0000-\u0020\u007f]/.test(host)
                || !/^[0-9]{1,5}$/.test(port) || Number(port) < 1 || Number(port) > 65535
                || !ENCODINGS.includes(encoding) || !['core', 'windows'].includes(networkOrigin)) return null;
        const target = { host, port: String(Number(port)), encoding, networkOrigin };
        for (const [name, { values }] of Object.entries(OPTIONS)) {
            target[name] = value[name] === undefined ? values[0] : value[name];
            if (!values.includes(target[name])) return null;
        }
        return target;
    }

    function normalizeProfile(value) {
        const target = normalizeTarget(value);
        const name = typeof value?.name === 'string' ? value.name.trim() : '';
        return target && name && name.length <= NAME_MAX_LENGTH && !/[\u0000-\u001f\u007f]/.test(name)
            ? { name, ...target, ...agentSettings(value) } : null;
    }

    const same = (left, right) => JSON.stringify(left) === JSON.stringify(right);
    const endpointKey = target => `${target.host.toLowerCase()}\u0000${target.port}\u0000${target.networkOrigin}`;

    // Unreadable profiles are an error, so a later save cannot replace them with an empty list.
    function loadProfiles(storage) {
        const stored = JSON.parse(storage.getItem(PROFILES_KEY) ?? '[]');
        const profiles = Array.isArray(stored) ? stored.map(normalizeProfile) : [null];
        if (profiles.includes(null) || new Set(profiles.map(profile => profile.name)).size !== profiles.length) {
            throw new Error('Telnet profiles are unreadable.');
        }
        return profiles;
    }

    function saveProfiles(storage, profiles) {
        storage.setItem(PROFILES_KEY, JSON.stringify(profiles));
    }

    function normalizeHistory(value) {
        const seen = new Set();
        return (Array.isArray(value) ? value : []).map(normalizeTarget).filter(target => {
            if (!target || seen.has(endpointKey(target))) return false;
            seen.add(endpointKey(target));
            return true;
        }).slice(0, HISTORY_LIMIT);
    }

    function loadHistory(storage) {
        try { return normalizeHistory(JSON.parse(storage.getItem(HISTORY_KEY) ?? '[]')); }
        catch { return []; }
    }

    function saveHistory(storage, history) {
        storage.setItem(HISTORY_KEY, JSON.stringify(normalizeHistory(history)));
    }

    function uniqueName(name, profiles) {
        const used = new Set(profiles.map(profile => profile.name));
        let result = name.slice(0, NAME_MAX_LENGTH);
        for (let index = 2; used.has(result); index++) {
            const suffix = ` (${index})`;
            result = name.slice(0, NAME_MAX_LENGTH - suffix.length).trimEnd() + suffix;
        }
        return result;
    }

    // Prefer the selected profile, then the only profile for this endpoint, then add one.
    function saveConnection(profiles, target, selectedName = '') {
        const matches = profiles.filter(profile => endpointKey(profile) === endpointKey(target));
        const current = matches.find(profile => profile.name === selectedName) || (matches.length === 1 ? matches[0] : null);
        const profile = { name: current?.name || uniqueName(`${target.host}:${target.port}`, profiles), ...target,
            ...agentSettings(current) };
        if (current) profiles[profiles.indexOf(current)] = profile;
        else profiles.push(profile);
        return profile;
    }

    // Imports add profiles and never overwrite one that is already here.
    function mergeProfiles(profiles, imported) {
        const result = [...profiles];
        for (const profile of imported) {
            if (!result.some(existing => same(existing, profile))) {
                result.push({ ...profile, name: uniqueName(profile.name, result) });
            }
        }
        return result;
    }

    function normalizeImport(value) {
        return {
            profiles: (Array.isArray(value?.profiles) ? value.profiles : []).map(normalizeProfile).filter(Boolean),
            history: normalizeHistory(value?.history)
        };
    }

    function toFormFields(target) {
        return Object.fromEntries(Object.entries(OPTIONS).map(([name, { field }]) => [field, target[name]]));
    }

    function fromFormFields(form) {
        return normalizeTarget({ host: form.host, port: form.port, encoding: form.encoding,
            networkOrigin: form.network_origin || 'core',
            ...Object.fromEntries(Object.entries(OPTIONS).map(([name, { field }]) => [name, form[field]])) });
    }

    // The connection form and Settings share one set of option controls.
    function createOptionFields(container, t) {
        const labels = {
            'enterKey:auto': t('telnet.options.enter_auto'), 'enterKey:cr': 'CR', 'enterKey:cr-nul': 'CR NUL', 'enterKey:lf': 'LF',
            'backspace:del': 'DEL (^?)', 'backspace:bs': 'BS (^H)',
            'localEcho:off': t('telnet.options.off'), 'localEcho:auto': t('telnet.options.echo_auto'),
            'negotiation:active': t('telnet.options.negotiation_active'),
            'negotiation:passive': t('telnet.options.negotiation_passive'),
            'keepalive:0': t('telnet.options.off')
        };
        const titles = {
            terminalType: t('telnet.options.terminal_type'), enterKey: t('telnet.options.enter_key'),
            backspace: t('telnet.options.backspace'), localEcho: t('telnet.options.local_echo'),
            negotiation: t('telnet.options.negotiation'), keepalive: t('telnet.options.keepalive')
        };
        const selects = {};
        for (const [name, { values }] of Object.entries(OPTIONS)) {
            const label = document.createElement('label');
            const title = document.createElement('span');
            title.textContent = titles[name];
            const select = document.createElement('select');
            select.dataset.telnetOption = name;
            select.append(...values.map(value => new Option(labels[`${name}:${value}`]
                || (name === 'keepalive' ? t('telnet.options.seconds', { seconds: value }) : value), value)));
            label.append(title, select);
            container.append(label);
            selects[name] = select;
        }
        return {
            read: () => Object.fromEntries(Object.entries(selects).map(([name, select]) => [name, select.value])),
            write: target => Object.entries(selects).forEach(([name, select]) => {
                select.value = target?.[name] ?? OPTIONS[name].values[0];
            }),
            changed: () => Object.entries(selects).some(([name, select]) => select.value !== OPTIONS[name].values[0])
        };
    }

    return { NAME_MAX_LENGTH, HISTORY_LIMIT, OPTIONS, normalizeTarget, normalizeProfile, same, endpointKey, loadProfiles,
        saveProfiles, loadHistory, saveHistory, uniqueName, saveConnection, mergeProfiles, normalizeImport,
        toFormFields, fromFormFields, createOptionFields };
});
