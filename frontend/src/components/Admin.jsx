import React, { useEffect, useState } from 'react'

const egp = n => n.toLocaleString('en-EG') + ' EGP'
const STATUSES = ['received', 'done', 'cancelled']

function StatusBtns({ kind, item, onSet, onError }) {
  const [busy, setBusy] = useState(false)
  async function set(status) {
    if (status === item.status) return
    setBusy(true)
    try {
      const r = await fetch('/api/admin/status', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind, ref: item.ref, status })
      })
      if (r.ok) {
        onSet(item.ref, status)
        onError(item.ref, '')
      } else {
        // The server refuses some changes on purpose, for example putting a cancelled
        // booking back on a seat that has been booked again. Say why instead of
        // leaving the buttons looking dead.
        let reason = 'That change was refused. Reload and try again.'
        try {
          const body = await r.json()
          if (body && body.detail) reason = body.detail
        } catch {}
        onError(item.ref, reason)
      }
    } catch {
      onError(item.ref, 'Could not reach the server. Try again.')
    }
    setBusy(false)
  }
  return (
    <div className="status-btns">
      {STATUSES.map(s => (
        <button key={s} type="button" disabled={busy}
          className={'status-btn st-' + s + (item.status === s ? ' on' : '')}
          onClick={() => set(s)}>{s}</button>
      ))}
    </div>
  )
}

function ChangePassword({ onDone }) {
  const [cur, setCur] = useState('')
  const [next, setNext] = useState('')
  const [msg, setMsg] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  async function submit() {
    setErr(''); setMsg(''); setBusy(true)
    try {
      const r = await fetch('/api/admin/change-password', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ current_password: cur, new_password: next })
      })
      const d = await r.json().catch(() => ({}))
      if (!r.ok) setErr(typeof d.detail === 'string' ? d.detail : 'Could not change the password.')
      else { setMsg('Password changed. Signing you out…'); setCur(''); setNext(''); onDone() }
    } catch { setErr('Network problem, please try again.') }
    setBusy(false)
  }
  return (
    <div className="booking auth-card admin-pw">
      <h3 className="admin-sec">Change password</h3>
      <div className="form-grid auth-grid">
        <label>Current password<input type="password" value={cur} maxLength="100" autoComplete="current-password"
          onChange={e => setCur(e.target.value)} /></label>
        <label>New password<input type="password" value={next} maxLength="100" autoComplete="new-password"
          onChange={e => setNext(e.target.value)} /></label>
      </div>
      <p className="auth-hint">At least 6 characters. All signed-in sessions end when it changes.</p>
      {err && <p className="form-err">{err}</p>}
      {msg && <p className="muted">{msg}</p>}
      <div className="book-btns auth-btns">
        <button className="btn btn-solid" type="button" disabled={!cur || next.length < 6 || busy} onClick={submit}>
          {busy ? 'One moment…' : 'Update password'}
        </button>
      </div>
    </div>
  )
}

export default function Admin() {
  const [me, setMe] = useState(null)
  const [password, setPassword] = useState('')
  const [setupToken, setSetupToken] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)
  const [data, setData] = useState(null)
  const [rowErrors, setRowErrors] = useState({})

  const load = () => fetch('/api/admin/summary').then(r => r.ok ? r.json() : null).then(setData).catch(() => {})
  useEffect(() => {
    fetch('/api/admin/me').then(r => r.json()).then(setMe).catch(() => setMe({ logged_in: false, password_set: true }))
  }, [])
  useEffect(() => { if (me?.logged_in) load() }, [me?.logged_in])

  async function login() {
    setErr(''); setBusy(true)
    try {
      const r = await fetch('/api/admin/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password, setup_token: setupToken })
      })
      const d = await r.json()
      if (!r.ok) setErr(typeof d.detail === 'string' ? d.detail : 'Login failed.')
      else setMe({ logged_in: true, password_set: true })
    } catch { setErr('Network problem, please try again.') }
    setBusy(false)
  }
  async function logout() {
    await fetch('/api/admin/logout', { method: 'POST' }).catch(() => {})
    setMe({ logged_in: false, password_set: true }); setData(null); setPassword('')
  }
  const onError = (ref, message) => setRowErrors(e => ({ ...e, [ref]: message }))
  const onSet = (ref, status) => setData(d => ({
    bookings: d.bookings.map(b => b.ref === ref ? { ...b, status } : b),
    orders: d.orders.map(o => o.ref === ref ? { ...o, status } : o),
  }))

  if (!me) return null

  if (!me.logged_in) return (
    <div className="booking auth-card">
      <h2 className="auth-title">Cinema admin</h2>
      <p className="auth-sub">{me.password_set
        ? 'Enter the admin password.'
        : 'First visit: this deployment needs its ADMIN_SETUP_TOKEN, and the password you enter becomes the admin password.'}</p>
      <div className="form-grid auth-grid">
        {!me.password_set && <label>Setup token<input type="password" value={setupToken} maxLength="200"
          autoComplete="off"
          onChange={e => setSetupToken(e.target.value)} /></label>}
        <label>Password<input type="password" value={password} maxLength="100"
          autoComplete={me.password_set ? 'current-password' : 'new-password'}
          onChange={e => setPassword(e.target.value)}
          onKeyDown={e => e.key === 'Enter' && password.length >= 6 && !busy && login()} /></label>
      </div>
      <p className="auth-hint">At least 6 characters.</p>
      {err && <p className="form-err">{err}</p>}
      <div className="book-btns auth-btns">
        <button className="btn btn-solid" type="button" disabled={password.length < 6 || busy} onClick={login}>
          {busy ? 'One moment…' : me.password_set ? 'Log in' : 'Create admin & log in'}
        </button>
      </div>
    </div>
  )

  return (
    <div className="admin">
      <div className="admin-head">
        <h2 className="auth-title">Cinema admin</h2>
        <div className="admin-tools">
          <button className="btn btn-ghost" type="button" onClick={load}>Refresh</button>
          <button className="btn btn-ghost" type="button" onClick={logout}>Log out</button>
        </div>
      </div>
      {!data ? <p className="muted">Loading…</p> : (<>
        <h3 className="admin-sec">Ticket bookings ({data.bookings.length})</h3>
        {data.bookings.length === 0 && <p className="muted">No bookings yet.</p>}
        <div className="admin-list">
          {data.bookings.map(b => (
            <div className="admin-row" key={b.ref}>
              <div className="admin-main">
                <b>{b.ref}</b> · {b.movie} · {b.date} {b.time} · seats {b.seats.join(', ')}
                {b.combos.length > 0 && <> · snacks: {b.combos.map(c => c.name + ' x' + c.qty).join(', ')}</>}
                <div className="admin-sub">{b.name} · {b.phone} · {egp(b.total)} · {b.created_at?.slice(0, 16).replace('T', ' ')}</div>
              </div>
              {rowErrors[b.ref] && <p className="form-err admin-row-err">{rowErrors[b.ref]}</p>}
              <StatusBtns kind="booking" item={b} onSet={onSet} onError={onError} />
            </div>
          ))}
        </div>
        <h3 className="admin-sec">Snack orders ({data.orders.length})</h3>
        {data.orders.length === 0 && <p className="muted">No snack orders yet.</p>}
        <div className="admin-list">
          {data.orders.map(o => (
            <div className="admin-row" key={o.ref}>
              <div className="admin-main">
                <b>{o.ref}</b> · {o.items.map(i => i.name + ' x' + i.qty).join(', ')}
                {o.booking_ref && <> · for ticket {o.booking_ref}</>}
                <div className="admin-sub">{o.name} · {o.phone} · {egp(o.total)} · {o.created_at?.slice(0, 16).replace('T', ' ')}</div>
              </div>
              {rowErrors[o.ref] && <p className="form-err admin-row-err">{rowErrors[o.ref]}</p>}
              <StatusBtns kind="order" item={o} onSet={onSet} onError={onError} />
            </div>
          ))}
        </div>
      </>)}
      <ChangePassword onDone={logout} />
    </div>
  )
}
