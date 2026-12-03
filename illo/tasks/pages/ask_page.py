"""Request pages use the same session and answer service as Slack."""

import hashlib
import hmac
import re
from datetime import UTC, datetime
from html import escape as e
from urllib.parse import urlencode

from illo.asks import cards, evidence, proof, service
from illo.channels.slack.tasks import _visible
from illo.db import one
from illo.ledger import ask_workflow as ledger
from illo.ledger import asks as asks_ledger
from illo.ledger import audit, items
from illo.ledger import board as board_ledger
from illo.tasks.pages import markdown, outside, render, signin
from illo.tasks.pages.files import file_response
from illo.tasks.pages.links import safe_link


def seen(row):
    fields = {key: row[key] for key in ('id', 'state', 'question', 'options', 'answered_at')}
    fields['answered_at'] = str(fields['answered_at'])
    fields['looks_done_at'] = str(row.get('looks_done_at'))
    ev = row.get('looks_done_evidence')
    fields['looks_done_key'] = ev.get('key') if isinstance(ev, dict) else None
    return hashlib.sha256(proof.compact(fields).encode()).hexdigest()


def form(ask_id, csrf, stamp, *, option=None, label='', primary=False, board=False, back=''):
    return (f'<form method="post" action="/web/a/{ask_id}/answer">'
            f'<input type="hidden" name="csrf" value="{e(csrf)}">'
            f'<input type="hidden" name="seen" value="{e(stamp)}">'
            + ('<input type="hidden" name="from" value="board">' if board else '')
            + (f'<input type="hidden" name="back" value="{e(back)}">' if back else '')
            + (f'<input type="hidden" name="option" value="{e(option)}">' if option is not None else
               '<textarea name="text" required maxlength="4000" placeholder="Your answer"></textarea>')
            + f'<button class="{"btn go" if primary else "btn"}">{e(label)}</button></form>')


def action_form(ask_id, csrf, stamp, *, action, label, evidence_key='', primary=False, board=False, back=''):
    return (f'<form method="post" action="/web/a/{ask_id}/answer">'
            f'<input type="hidden" name="csrf" value="{e(csrf)}">'
            f'<input type="hidden" name="seen" value="{e(stamp)}">'
            + ('<input type="hidden" name="from" value="board">' if board else '')
            + (f'<input type="hidden" name="back" value="{e(back)}">' if back else '')
            + f'<input type="hidden" name="action" value="{e(action)}">'
            + (f'<input type="hidden" name="evidence_key" value="{e(evidence_key)}">' if evidence_key else '')
            + f'<button class="{"btn go" if primary else "btn"}">{e(label)}</button></form>')


def prose(text, end=''):
    """A long text shows its first part. The reader opens the rest."""
    head, rest = markdown.cut(text)
    return ('<div class="body prose">' + markdown.render(head)
            + ('<details class="more"><summary>The rest of the text</summary>' + markdown.render(rest) + '</details>'
               if rest else '') + end + '</div>')


def address_html(value):
    url, title = proof.address(value)
    if title == url:
        title = re.sub(r'^https?://(?:www\.)?', '', url)
    # The task link rule is stricter for HTTP. Markdown also accepts external HTTP links.
    return markdown.link(url, title) if safe_link(url) or markdown.safe_url(url) else e(title)


def short(value):
    """A link, a number, or a few words: one line of the facts list, not a block of its own."""
    if proof.saved_ref(value) or isinstance(value, (dict, list)):
        return False
    return not isinstance(value, str) or bool(proof.address(value)) or (len(value) <= 80 and '\n' not in value)


async def value_html(conn, value, label, person, depth=0, *, compact=False, saved=None):
    if proof.saved_ref(value):
        item = (saved[value] if saved is not None else
                (await proof.saved_items(conn, value, 'person:' + person['key']))[value])
        if not item:
            return '<section class="block"><h2>' + e(label) + '</h2><div class="missing">You cannot see this saved item.</div></section>'
        if compact:
            return '<div class="body prose"><p>' + e(item['title']) + '</p></div>'
        # The block has the title of the item. A first heading in the text says the same thing again.
        text = re.sub(r'\A\s*# [^\n]*\n?', '', item['body'])
        return ('<section class="block"><h2>' + e(item['title']) + '</h2>' + prose(text, '<p class="by">'
                + e(f"Saved item {value[6:]} · {render.time(item['source_at'] or item['created_at'], person)}")
                + '</p>') + '</section>')
    if isinstance(value, str):
        if proof.address(value):
            return '<div class="body prose"><p>' + address_html(value) + '</p></div>'
        return prose(value.splitlines()[0][:240] if compact and value else value)
    if isinstance(value, (dict, list)) and depth < 2:
        pairs = value.items() if isinstance(value, dict) else [(None, child) for child in value]
        body = '<ul class="links">'
        for key, child in pairs:
            body += '<li>' + (e(str(key)) + ': ' if key is not None else '')
            body += await value_html(conn, child, proof.label(key) if key is not None else label, person, depth + 1, compact=compact, saved=saved)
            body += '</li>'
        return body + '</ul>'
    return '<div class="body prose"><p>' + e(proof.scalar(value)) + '</p></div>'


def request_intro(row, data, person, *, board=False, show_looks_done=None):
    owner = data['owner'] or {}
    mine = person['id'] == row['owner_person_id']
    body = '<ul class="chips">'
    if row['state'] == 'open':
        days = max(0, (datetime.now(UTC) - row['created_at']).days)
        since = 'today' if days == 0 else '1 day' if days == 1 else f'{days} days'
        wait = 'you' if mine else owner.get('name', 'Unknown')
        body += '<li class="wait">' + e(f'Waits for {wait} · {since}') + '</li>'
    body += '<li>' + ('Open' if row['state'] == 'open' else 'Answered' if row['state'] == 'answered' else 'Closed') + '</li>'
    looks_done_visible = bool(row.get('looks_done_at')) if show_looks_done is None else bool(show_looks_done)
    if row['state'] == 'open' and looks_done_visible:
        body += '<li class="wait">Looks done</li>'
    body += '<li>' + e('From: ' + cards.who(data)[1]) + '</li>'
    if row['due_at']:
        body += '<li>' + e('Due: ' + render.time(row['due_at'], person)) + '</li>'
    if board and row.get('board_thread_id'):
        body += (f'<li><a href="/web/board/t/{row["board_thread_id"]}">Board: '
                 + e(row['board_thread_title'][:40]) + '</a></li>')
    body += '</ul><h1>' + (f'<a href="/web/a/{row["id"]}">' + e(row['question']) + '</a>' if board else e(row['question'])) + '</h1><p class="ask">' + e(cards.first_line(data)) + '</p>'
    return body


async def looks_done_section(conn, row, person, csrf, stamp, *, board=False):
    ev = row.get('looks_done_evidence')
    if row['state'] != 'open' or not row.get('looks_done_at') or not isinstance(ev, dict):
        return ''
    kind = ev.get('kind')
    detail = ''
    if kind in {'github_issue', 'github_pr'}:
        url = ev.get('url') or ''
        ref = ev.get('ref') or url
        link = markdown.link(url, ref) if url and (safe_link(url) or markdown.safe_url(url)) else e(ref)
        title = ev.get('title')
        title_part = f' — {e(title)}' if title and title != ref else ''
        verb = 'merged' if kind == 'github_pr' else 'closed'
        closed_at = evidence.parse_timestamp(ev.get('closed_at'))
        when = f' on {e(render.time(closed_at, person))}' if closed_at else ''
        detail = f'<div class="body prose"><p>{link}{title_part} was {verb}{when}.</p></div>'
    elif kind == 'saved_item':
        ref = ev.get('ref') or ''
        item = await items.get(conn, ref, principal='person:' + person['key']) if proof.saved_ref(ref) else None
        if not item or item.get('visibility') != 'team':
            return ''
        title = item['title'] or ref
        label = f'{ref} — {title}' if title != ref else ref
        created_at = item['source_at'] or item['created_at']
        when = f' · {e(render.time(created_at, person))}' if created_at else ''
        detail = f'<div class="body prose"><p>Newer saved item: {e(label)}{when}</p></div>'
        if not board:
            text = re.sub(r'\A\s*# [^\n]*\n?', '', item['body'])
            detail += prose(text)
    else:
        url = ev.get('url') or ''
        ref = ev.get('ref') or url
        link = markdown.link(url, ref) if url and (safe_link(url) or markdown.safe_url(url)) else e(ref)
        detail = f'<div class="body prose"><p>Evidence: {link}</p></div>'
    actions = ''
    if person['id'] == row['owner_person_id']:
        ev_token = evidence.mark_token(row) or ''
        actions = ('<div class="in">'
                   + action_form(row['id'], csrf, stamp, action='done', label='Done',
                                 evidence_key=ev_token, primary=True, board=board)
                   + action_form(row['id'], csrf, stamp, action='still_open', label='Still open',
                                 evidence_key=ev_token, primary=False, board=board)
                   + '</div>')
    return '<section class="block looks-done"><h2>Looks done</h2>' + detail + actions + '</section>'


async def request_blocks(ctx, conn, row, person):
    body = ''
    files, posters = await outside.file_positions(conn, ask_id=row['id'])
    for position, block in enumerate(row.get('blocks', [])):
        body += await render.block_html(ctx, f"/web/a/{row['id']}/file", position, block, person,
                                        files=files, posters=posters, repo_images=False)
    return body


def request_actions(row, person, csrf, stamp, *, board=False):
    body = ''
    if row['state'] == 'open' and person['id'] == row['owner_person_id']:
        body += '<div class="decide"><div class="in">'
        for option in sorted(row['options'], key=lambda o: o['id'] != row['recommended_option']):
            body += form(row['id'], csrf, stamp, option=option['id'], label=option['label'],
                         primary=option['id'] == row['recommended_option'], board=board)
        body += ('<details><summary class="btn">Other answer…</summary>'
                 + form(row['id'], csrf, stamp, label='Send the answer', primary=True, board=board) + '</details></div></div>')
    return body


async def request_proof(conn, row, person, *, compact=False):
    body = ''
    material = row['proof']
    if compact:
        entries = list(proof.entries(material, row.get('proof_order')))
        if text := proof.body(material):
            entries.insert(0, ('text' if material.get('text') else 'body', text))
        saved = await proof.saved_items(conn, [value for _, value in entries[:3]], 'person:' + person['key'])
        for key, value in entries[:3]:
            body += '<section class="block proof-short"><h2>' + e(proof.label(key)) + '</h2>'
            body += await value_html(conn, value, proof.label(key), person, compact=True, saved=saved) + '</section>'
        if len(entries) > 3:
            body += f'<p><a href="/web/a/{row["id"]}">Open the page for all of it</a></p>'
        return body
    if text := proof.body(material):
        content = await value_html(conn, text, proof.label('text' if material.get('text') else 'body'), person)
        body += content if proof.saved_ref(text) else '<section class="block">' + content + '</section>'
    facts = []

    def facts_html():
        text = ('<section class="block"><dl class="facts">' + ''.join(facts) + '</dl></section>') if facts else ''
        facts.clear()
        return text

    for key, value in proof.entries(material, row.get('proof_order')):
        label = proof.label(key)
        if short(value):
            facts.append('<dt>' + e(label) + '</dt><dd>'
                         + (address_html(value) if proof.address(value) else e(_visible(proof.scalar(value)))) + '</dd>')
            continue
        body += facts_html()
        if proof.saved_ref(value):
            body += await value_html(conn, value, label, person)
            continue
        if key == 'links':
            content = '<ul class="links">' + ''.join('<li>' + markdown.link(url, title) + '</li>'
                                                    for url, title in proof.links(value))
            for ref in proof.references(value):
                content += '<li>' + await value_html(conn, ref, label, person) + '</li>'
            content += '</ul>'
        else:
            content = await value_html(conn, value, label, person)
        body += '<section class="block"><h2>' + e(label) + '</h2>' + content + '</section>'
    body += facts_html()
    return body


async def page(ctx, conn, row, person, token, *, message=''):
    data = await ledger.card_data(conn, row)
    owner = data['owner'] or {}
    mine = person['id'] == row['owner_person_id']
    csrf, stamp = signin.csrf(token), seen(row)
    looks_done_html = await looks_done_section(conn, row, person, csrf, stamp)
    body = (render.top(f"Request {row['id']}", person, csrf) + '<main>'
            + request_intro(row, data, person, show_looks_done=bool(looks_done_html)))
    body += render.notice(message)
    if row['state'] == 'answered':
        if data['rule']:
            body += render.notice('A rule of yours answered: ' + data['rule']['text'])
        else:
            answer = next((o['label'] for o in row['options'] if o['id'] == row['answer_option']), row['answer_text'] or '')
            name = 'You' if mine else owner.get('name', 'Unknown')
            body += render.notice(f"{name} answered on {render.time(row['answered_at'], person)}: {answer}")
    elif row['state'] == 'cancelled' and row.get('closed_by_agent') and row.get('close_evidence_url'):
        url = row['close_evidence_url']
        link = markdown.link(url, url) if safe_link(url) or markdown.safe_url(url) else e(url)
        body += f'<p class="notice">Closed by {e(row["closed_by_agent"])}, evidence: {link}</p>'
    elif row['state'] != 'open':
        body += render.notice('This question is closed. No answer is needed.')
    body += looks_done_html
    body += await request_blocks(ctx, conn, row, person)
    body += await request_proof(conn, row, person)
    details = [o for o in row['options'] if o.get('detail')]
    if details and row['state'] == 'open' and mine:
        body += '<h2>The options</h2><ul class="links">' + ''.join(
            '<li>' + e(o['label'] + ': ' + o['detail']) + '</li>' for o in details) + '</ul>'
    body += '</main>'
    body += request_actions(row, person, csrf, stamp)
    return render.document(body, title=f"Request {row['id']} · Illo")


async def route(ctx, request, ask_id, *, file_position=None):
    from illo.tasks.pages.web import form_data, html, missing, origin_ok, redirect

    token = request.cookies.get(signin.SESSION_COOKIE, '')
    answered = None
    stale_response = None
    refresh_force = False
    async with ctx.pool.connection() as conn:
        person = await signin.session(conn, token)
        if not person:
            if file_position is not None:
                return missing('The request was not found.')
            return redirect('/web/signin?' + urlencode({'next': f'/web/a/{ask_id}'}), 302)
        values = await form_data(request, limit=65_536) if request.method == 'POST' else {}
        if request.method == 'POST' and (not origin_ok(ctx, request) or not signin.valid_csrf(token, values.get('csrf', ''))):
            return html(render.document('<main><p>The form is invalid. Read the page again.</p></main>'), 403)
        row = await ledger.page_read(conn, ask_id, person['id'], lock=request.method == 'POST')
        if not row:
            return missing('The request was not found.')
        if file_position is not None:
            return (await file_response(conn, request, file_position, ask_id=ask_id)
                    or missing('The request was not found.'))
        if request.method == 'GET':
            return html(await page(ctx, conn, row, person, token))
        if person['id'] != row['owner_person_id']:
            return html(render.document('<main><p>This action is not available.</p></main>'), 403)
        if not hmac.compare_digest(seen(row).encode(), values.get('seen', '').encode()):
            return html(await page(ctx, conn, row, person, token,
                                  message='The request changed after you opened the page. Read it again.'))
        if not await service.is_live(conn, row):
            row = await ledger.page_read(conn, ask_id, person['id'])
            return html(await page(ctx, conn, row, person, token, message='This question is closed. No answer is needed.'))
        action = values.get('action')
        destination = f'/web/board#a{ask_id}' if values.get('from') == 'board' else f'/web/a/{ask_id}'
        if action in {'done', 'still_open'}:
            current_token = evidence.mark_token(row)
            submitted_token = values.get('evidence_key', '')
            if (
                not current_token
                or not submitted_token
                or not hmac.compare_digest(submitted_token.encode(), current_token.encode())
            ):
                stale_response = html(await page(ctx, conn, row, person, token,
                                                 message='The request changed after you opened the page. Read it again.'))
            elif not await evidence.evidence_still_qualifies(conn, row, owner_key=person['key']):
                current_key = row['looks_done_evidence']['key']
                row = await asks_ledger.clear_looks_done(conn, ask_id, expected_key=current_key) or row
                refresh_force = True
                stale_response = html(await page(ctx, conn, row, person, token,
                                                 message='The request changed after you opened the page. Read it again.'))
        if stale_response is None:
            if action == 'still_open':
                current_key = row['looks_done_evidence']['key']
                await asks_ledger.dismiss_looks_done(
                    conn, ask_id, person_id=person['id'], expected_key=current_key
                )
                await audit.write(conn, principal='person:' + person['key'], tool='ask_still_open', args={'id': ask_id},
                                  decision='allow', reason='The person cleared the looks-done mark on the request page.',
                                  target=f'ask {ask_id}')
            else:
                if action == 'done':
                    option, text = None, evidence.done_answer_text(row)
                elif action is not None:
                    return html(render.document('<main><p>This action is not available.</p></main>'), 403)
                else:
                    option, text = values.get('option'), values.get('text', '')
                    if option is not None and not any(o['id'] == option for o in row['options']):
                        return html(render.document('<main><p>This action is not available.</p></main>'), 403)
                    if option is None and (not text.strip() or len(text) > 4000):
                        return html(await page(ctx, conn, row, person, token, message='Give an answer of 1 to 4,000 characters.'))
                try:
                    answered = await service.answer(conn, ask_id, person['id'], option=option,
                                                    text=text if option is None else None, workspace=ctx.workspace)
                except board_ledger.BoardError as exc:
                    return html(await page(ctx, conn, row, person, token, message=str(exc)))
                if not answered:
                    row = await ledger.page_read(conn, ask_id, person['id'])
                    return html(await page(ctx, conn, row, person, token, message='This question is closed. No answer is needed.'))
                await audit.write(conn, principal='person:' + person['key'], tool='ask_answer', args={'id': ask_id},
                                  decision='allow', reason='The person answers on the request page.', target=f'ask {ask_id}')
                from illo.tasks.pages.board_thread import bigint, path

                back = values.get('back', '')
                thread_id = bigint(back[7:]) if back.startswith('thread:') else None
                if thread_id is not None and (post_id := answered.get('board_post_id')) is not None:
                    bound = await one(conn, f"""SELECT 1 FROM board_threads b
                        JOIN board_posts answered ON answered.thread_id=b.id AND answered.id=%(post_id)s
                        WHERE b.id=%(thread_id)s AND {board_ledger.VISIBLE} AND (
                            EXISTS (SELECT 1 FROM board_posts p WHERE p.thread_id=b.id AND p.ask_id=%(ask_id)s)
                            OR EXISTS (SELECT 1 FROM board_escalations es WHERE es.thread_id=b.id AND es.ask_id=%(ask_id)s)
                        )""", {'thread_id': thread_id, 'ask_id': ask_id, 'person_id': person['id'], 'post_id': post_id})
                    if bound:
                        destination = f'{path(thread_id)}#post-{post_id}'
    if stale_response is not None:
        if refresh_force:
            await service.refresh_ask(ctx, ask_id, force=True)
        return stale_response
    await service.refresh_ask(ctx, ask_id)
    if answered and (scout_finding := answered.get('scout_task_finding')):
        from illo.deep import findings

        await findings.trigger_task_from_finding(
            ctx, person, scout_finding, channel=row.get('slack_channel'), ts=row.get('slack_ts')
        )
    return redirect(destination)
