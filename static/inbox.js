/* Messages for you: whoever tagged you, replied to you or asked you something with buttons. "My name" lists
   the messages that only name you, without the @; the number does not count them. Read here, or jump to the place in the
   chat. What is read is kept on the server (inbox.py), so phone and computer show the same. */
(function () {
    'use strict';
    const byId = id => document.getElementById(id);
    let view = 'unread';      // or 'all', 'named'
    let items = [];
    const open = new Set();   // whole text shown
    const keep = new Map();   // read while the list is open: they stay until it is closed
    let timer = null;
    let latest = 0;

    const isOpen = () => !byId('inbox-panel').classList.contains('hidden');

    async function load() {
        const mine = ++latest;
        let data;
        try {
            const res = await fetch(`/api/inbox${view === 'unread' ? '' : `?${view}=1`}`, { headers: { 'X-Session-Token': window.SESSION_TOKEN } });
            if (!res.ok) return;
            data = await res.json();
        } catch (e) { return; }  // offline: the next message or reconnect tries again
        if (mine !== latest) return;
        items = data.messages;
        const badge = byId('inbox-badge');
        badge.textContent = data.unread > 99 ? '99+' : data.unread;
        badge.classList.toggle('hidden', !data.unread);
        byId('inbox-unread').textContent = data.unread ? `Unread (${data.unread})` : 'Unread';
        byId('inbox-read-all').disabled = !(view === 'named' ? items.some(m => m.unread) : data.unread);
        if (isOpen()) draw();
    }

    // Many messages at once, for example after a reconnect, need only one request
    function loadSoon() {
        clearTimeout(timer);
        timer = setTimeout(load, 300);
    }

    async function markRead(ids) {
        try {
            await fetch('/api/inbox/read', {
                method: 'POST',
                headers: { 'X-Session-Token': window.SESSION_TOKEN, 'Content-Type': 'application/json' },
                body: JSON.stringify({ ids }),
            });
        } catch (e) { /* stays unread */ }
        load();
    }

    function when(m) {
        const d = new Date((m.timestamp || 0) * 1000);
        const time = (m.time || '').slice(0, 5);
        return d.toDateString() === new Date().toDateString() ? time
            : `${d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' })} ${time}`;
    }

    function button(label, onclick) {
        const b = document.createElement('button');
        b.type = 'button';
        b.textContent = label;
        b.onclick = e => { e.stopPropagation(); onclick(); };
        return b;
    }

    async function answer(m, choice, choices) {
        choices.querySelectorAll('button').forEach(b => { b.disabled = true; });
        await window.resolveDecision(m.id, choice);
        choices.querySelectorAll('button').forEach(b => { b.disabled = false; });  // in case it failed
        load();
    }

    function row(m) {
        const el = document.createElement('div');
        el.className = `inbox-item${m.unread ? ' unread' : ''}${open.has(m.id) ? ' open' : ''}`;
        el.dataset.id = m.id;
        const head = document.createElement('div');
        head.className = 'inbox-head';
        const who = document.createElement('span');
        who.className = 'who';
        who.style.color = getColor(m.sender);
        who.textContent = m.sender;
        head.append(who, `#${m.channel || 'general'}`, ` ${when(m)}`);
        el.append(head);
        if (m.reply_quote) {
            const quote = document.createElement('div');
            quote.className = 'inbox-quote';
            quote.textContent = `↩ ${m.reply_quote.sender}: ${m.reply_quote.text}`;
            el.append(quote);
        }
        const text = document.createElement('div');
        text.className = 'inbox-text msg-text';
        text.innerHTML = renderMarkdown(m.text || '');
        if (!m.text && m.attachments?.length) text.textContent = 'Attachment';
        el.append(text);
        const meta = m.metadata || {};
        if (m.type === 'decision' && meta.choices?.length) {
            const choices = document.createElement('div');
            choices.className = 'decision-choices';
            if (meta.resolved) {
                choices.innerHTML = `<div class="decision-resolved">You chose: <strong>${escapeHtml(meta.chosen || '')}</strong></div>`;
            } else {
                choices.append(...meta.choices.map(c => {
                    const b = button(c, () => answer(m, c, choices));
                    b.className = 'decision-choice';
                    return b;
                }));
            }
            el.append(choices);
        }
        if (open.has(m.id)) {
            const actions = document.createElement('div');
            actions.className = 'inbox-actions';
            actions.append(button('Show in chat', () => jump(m, false)), button('Reply', () => jump(m, true)));
            el.append(actions);
        }
        el.onclick = e => {
            if (e.target.closest('a, button') || String(window.getSelection())) return;
            if (open.has(m.id)) open.delete(m.id);
            else {
                open.add(m.id);
                if (m.unread) { m.unread = false; keep.set(m.id, m); markRead([m.id]); }
            }
            draw();
        };
        return el;
    }

    function draw() {
        const list = byId('inbox-list');
        const panel = byId('inbox-panel');
        const scroll = panel.scrollTop;
        byId('inbox-unread').classList.toggle('active', view === 'unread');
        byId('inbox-all').classList.toggle('active', view === 'all');
        byId('inbox-named').classList.toggle('active', view === 'named');
        const known = new Set(items.map(m => m.id));
        const shown = [...items, ...[...keep.values()].filter(m => !known.has(m.id))].sort((a, b) => b.id - a.id);
        list.innerHTML = '';
        if (!shown.length) {
            const empty = document.createElement('div');
            empty.className = 'inbox-empty';
            empty.textContent = {
                unread: 'Nothing unread. Messages show up here when someone tags you, replies to you or asks you something with buttons.',
                all: 'Nobody has written to you yet.',
                named: 'Nobody has named you without the @ yet.',
            }[view];
            list.append(empty);
        }
        list.append(...shown.map(row));
        panel.scrollTop = scroll;
    }

    async function jump(m, reply) {
        closeInbox();
        const channel = m.channel || 'general';
        if (channel !== window.activeChannel) window.switchChannel(channel);
        await scrollToMessage(m.id);
        if (reply) {
            startReply(m.id);  // makes the message box taller, which stops the scrolling
            requestAnimationFrame(() => scrollToMessage(m.id));
        }
    }

    function closeInbox() {
        byId('inbox-panel').classList.add('hidden');
        byId('inbox-toggle').classList.remove('active');
        keep.clear();
        open.clear();
    }

    function toggleInbox() {
        if (isOpen()) { closeInbox(); return; }
        closeMobileOverlays('inbox');
        view = 'unread';
        byId('inbox-panel').classList.remove('hidden');
        byId('inbox-toggle').classList.add('active');
        byId('inbox-panel').scrollTop = 0;
        draw();
        load();
    }

    window.showInbox = v => { view = v; items = []; keep.clear(); load(); };
    window.markInboxRead = async () => {
        if (view === 'all') { view = 'unread'; await load(); }  // "All" has only the newest 100, unread ones may be older
        markRead(items.filter(m => m.unread).map(m => m.id));
    };
    window.toggleInbox = toggleInbox;
    window.closeInbox = closeInbox;
    for (const type of ['settings', 'message', 'delete', 'edit', 'inbox']) Hub.on(type, loadSoon);
})();
