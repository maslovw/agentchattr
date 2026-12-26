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
    const busy = new Set();   // answers on their way
    const swiped = new Set(); // swiped away, the server does not know it yet
    let finger = null;        // the row that is being swiped; nothing is redrawn meanwhile
    let drawn = null;         // what the list shows: { view, json }
    let movedAt = -1e9;       // when the rows last moved by themselves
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
        hideSwiped();
        const badge = byId('inbox-badge');
        badge.textContent = data.unread > 99 ? '99+' : data.unread;
        badge.classList.toggle('hidden', !data.unread);
        byId('inbox-unread').textContent = data.unread ? `Unread (${data.unread})` : 'Unread';
        byId('inbox-read-all').disabled = !(view === 'named' ? items.some(m => m.unread) : data.unread);
        const json = JSON.stringify(items);  // most messages in the chat change nothing here
        if (isOpen() && !(drawn?.view === view && drawn.json === json)) draw();
    }

    // Many messages at once, for example after a reconnect, need only one request
    function loadSoon() {
        clearTimeout(timer);
        timer = setTimeout(load, 300);
    }

    async function markRead(ids) {
        let ok = false;
        try {
            ok = (await fetch('/api/inbox/read', {
                method: 'POST',
                headers: { 'X-Session-Token': window.SESSION_TOKEN, 'Content-Type': 'application/json' },
                body: JSON.stringify({ ids }),
            })).ok;
        } catch (e) { /* stays unread */ }
        for (const id of ids) swiped.delete(id);
        load();
        return ok;
    }

    function hideSwiped() {
        if (view === 'unread') items = items.filter(m => !swiped.has(m.id));
        else for (const m of items) if (swiped.has(m.id)) m.unread = false;
    }

    // Swipe an unread message to the left: it is read. Up and down still scrolls (touch-action in style.css).
    function swipe(el, m) {
        let from = null, dx = 0, block = false;
        const settle = (x, then) => {
            el.style.transition = 'transform 0.18s ease-out';
            el.style.transform = x;
            setTimeout(then, 190);
        };
        const free = () => { finger = null; if (isOpen()) draw(); };
        const back = () => settle('', free);
        el.addEventListener('pointerdown', e => {
            block = false;
            if (e.pointerType !== 'touch' || !e.isPrimary || finger || !m.unread) return;
            from = { x: e.clientX, y: e.clientY, at: e.timeStamp, id: e.pointerId };
            dx = 0;
        });
        el.addEventListener('pointermove', e => {
            if (!from || e.pointerId !== from.id) return;
            const x = e.clientX - from.x, y = e.clientY - from.y;
            if (finger !== el) {
                if (Math.hypot(x, y) < 10) return;
                if (finger || x > 0 || Math.abs(x) < Math.abs(y) * 1.2) { from = null; return; }
                finger = el;
                block = true;
                el.style.transition = 'none';
            }
            dx = Math.min(0, x);
            el.style.transform = `translateX(${dx}px)`;
            el.classList.toggle('far', dx < -el.offsetWidth * 0.35);
        });
        el.addEventListener('pointerup', e => {
            if (!from || e.pointerId !== from.id) return;
            const quick = dx < -50 && -dx / (e.timeStamp - from.at) > 0.6;
            from = null;
            if (finger !== el) return;
            if (dx < -el.offsetWidth * 0.35 || quick) away();
            else back();
        });
        el.addEventListener('pointercancel', () => { from = null; if (finger === el) back(); });
        el.addEventListener('click', e => { if (block) { e.stopPropagation(); e.preventDefault(); block = false; } }, true);

        function away() {
            swiped.add(m.id);
            el.classList.add('far');
            const done = async () => {
                hideSwiped();
                free();
                if (await markRead([m.id])) return;
                m.unread = true;  // it did not arrive: the message comes back
                if (!items.some(x => x.id === m.id)) items = [...items, m];
                drawn = null;
                if (isOpen()) draw();
            };
            if (view !== 'unread') { settle('', done); return; }
            settle('translateX(-100%)', () => {
                el.style.height = `${el.offsetHeight}px`;
                el.offsetHeight;
                el.classList.add('gone');
                setTimeout(done, 160);
            });
        }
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

    async function answer(m, choice) {
        if (busy.has(m.id) || performance.now() - movedAt < 800) return;  // the tap was meant for what was here before
        busy.add(m.id);
        draw();
        const ok = await window.resolveDecision(m.id, choice);
        busy.delete(m.id);
        if (ok) for (const x of [m, keep.get(m.id)]) if (x) x.metadata = { ...x.metadata, resolved: true, chosen: choice };
        draw();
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
                    const b = button(c, () => answer(m, c));
                    b.className = 'decision-choice';
                    b.disabled = busy.has(m.id);
                    return b;
                }));
            }
            el.append(choices);
        } else if (['job_proposal', 'rule_proposal'].includes(m.type) && meta.status && meta.status !== 'pending') {
            const status = document.createElement('div');
            status.className = 'decision-resolved';
            status.textContent = { accepted: 'Accepted', dismissed: 'Dismissed', activated: 'Activated', drafted: 'Added to drafts' }[meta.status] || meta.status;
            el.append(status);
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
        if (m.unread) swipe(el, m);
        return el;
    }

    function draw() {
        if (finger) return;       // when the finger is done
        const list = byId('inbox-list');
        const panel = byId('inbox-panel');
        const scroll = panel.scrollTop;
        // The rows being looked at stay where they are, also when a message arrives above them
        const at = el => el.getBoundingClientRect().top;
        const before = drawn?.view === view ? [...list.querySelectorAll('.inbox-item')].map(el => [el.dataset.id, at(el), el.offsetHeight]) : [];
        const top = panel.getBoundingClientRect().top;
        drawn = { view, json: JSON.stringify(items) };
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
        const now = new Map([...list.querySelectorAll('.inbox-item')].map(el => [el.dataset.id, el]));
        const stay = before.find(([id, y, height]) => y + height > top + 50 && now.has(id));
        if (stay) {
            panel.scrollTop += at(now.get(stay[0])) - stay[1];
            if (Math.abs(at(now.get(stay[0])) - stay[1]) > 2) movedAt = performance.now();
        }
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
        finger = null;
        drawn = null;
    }

    function toggleInbox() {
        if (isOpen()) { closeInbox(); return; }
        closeMobileOverlays('inbox');
        if (view !== 'unread') { view = 'unread'; items = []; }
        byId('inbox-panel').classList.remove('hidden');
        byId('inbox-toggle').classList.add('active');
        byId('inbox-panel').scrollTop = 0;
        draw();
        drawn = null;  // the first answer from the server starts at the top
        load();
    }

    window.showInbox = v => { view = v; items = []; finger = null; keep.clear(); load(); };
    window.markInboxRead = async () => {
        if (view === 'all') { view = 'unread'; await load(); }  // "All" has only the newest 100, unread ones may be older
        markRead(items.filter(m => m.unread).map(m => m.id));
    };
    window.toggleInbox = toggleInbox;
    window.closeInbox = closeInbox;
    // Rows that only stay because they were read here: the server does not send them again
    function changed(e) {
        const old = e.message && keep.get(e.message.id);
        if (old) { keep.set(old.id, { ...e.message, reply_quote: old.reply_quote, unread: false }); drawn = null; }
    }
    function gone(e) {
        for (const m of [...keep.values()]) {
            if (e.type === 'clear' ? !e.channel || e.channel === (m.channel || 'general') : (e.ids || []).includes(m.id)) { keep.delete(m.id); drawn = null; }
        }
    }
    for (const type of ['edit', 'message_update']) Hub.on(type, changed);
    for (const type of ['delete', 'clear']) Hub.on(type, gone);
    for (const type of ['settings', 'message', 'message_update', 'delete', 'clear', 'edit', 'inbox']) Hub.on(type, loadSoon);
})();
