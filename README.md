# Cinema

A full-stack cinema ticket-booking website. Dark green and black design with animations, real movies browsable by genre, seat booking with an interactive seat map, snack and combo ordering, and user accounts.

Live: https://cinema-silk-two.vercel.app

![The live site](docs/screenshot.jpg)

## The problem

A small cinema sells tickets and snacks at the counter, which means queues and double-booked seats. This site moves both online: the customer picks a show, picks exact seats on a seat map, orders snacks, and gets a booking reference. The manager sees every booking and moves it through received, done or cancelled.

## Stack

- **Frontend:** React (Vite)
- **Backend:** Python, FastAPI (REST API, auto docs at `/docs`)
- **Database:** PostgreSQL in production (Neon), SQLite locally

## Features

- 22 movies across 7 genres (Horror, Comedy, Romance, Action, Sci-Fi, Drama, Family) with original poster artwork
- 4-step booking: movie, day and time, seat map (standard and recliner rows), details, with double-booking protection and server-side totals
- Snack and combo ordering, standalone or tied to a ticket reference
- Sign up / log in (PBKDF2-hashed passwords, HttpOnly session cookie) with an account page for tickets and orders
- Animations: 3D poster tilt, cursor glow, scrolling ticker, scroll reveals

## How the seat protection works

Seats are rows in `booking_seats`, and the table has `UNIQUE(booking_id, seat)`. A second booking for the same seat and show fails at the database, not in the browser, so two people clicking at the same time cannot both get row F seat 7. Cancelled bookings are left out of the seat map and the clash check, so cancelling frees the seats. A cancelled booking can be put back to received or done only while its seats are still free: if a seat has been booked again, the change is refused with a 409 and the newer booking has to be cancelled first. Totals are recalculated on the server from the show and the combo prices, so a price edited in the browser changes nothing.

A ticket is looked up with its reference and the phone number it was booked with, and the lookup is rate limited, so a guessed reference alone returns nothing.

## Admin

`/admin` inside the site. On a fresh deployment the admin page only creates its first password when the `ADMIN_SETUP_TOKEN` environment variable is entered with it, so the first visitor cannot claim the dashboard; a request from the machine itself may create it without the token, so a clone run locally works out of the box. The password is stored as a hash. From there the dashboard shows the day's bookings, totals and snack orders, and moves a booking between received, done and cancelled. Login is rate limited to 10 attempts per 10 minutes per address.

## Run locally

```bash
pip install -r requirements.txt
cd frontend && npm install && npm run build && cd ..
uvicorn backend.main:app --reload
```

Open http://localhost:8000. Without `DATABASE_URL` the app uses a local SQLite file.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The API tests run on a temporary SQLite file: booking, the seat clash check, cancelled bookings freeing their seats, the phone-protected ticket lookup and its rate limit, the first-admin setup token, the activity list cap, and the client address used for rate limiting. The API also documents every route at `/docs`, which is the quickest way to try one.

## Deploy

Two options are set up:

- Vercel serverless with Neon Postgres. `vercel.json` and `app.py` are the entrypoint; set `DATABASE_URL`.
- Railway. `railpack.json` carries the start command; set `DATABASE_URL`.

## What it does not do

- No online payment. A booking is a reservation, and the ticket is paid at the counter.
- No email verification and no password reset. Signup creates the account immediately.
- No seat holds or timeouts. A booked seat stays booked.
- The alert email is optional. Without `RESEND_API_KEY` or the Gmail settings, bookings still work and no email is sent.

## Files

```
backend/main.py     the API: movies, showtimes, seats, bookings, orders, auth, admin
backend/db.py       schema, seed data (22 movies, combos) and queries
frontend/src        React app: booking steps, seat map, account, admin
app.py              Vercel entrypoint
```

## License

MIT

## Architecture

![Architecture](docs/architecture.png)

## How this was built

I chose the idea, wrote the requirements and decided what shipped.
An AI assistant wrote a large part of the code with me, including most of the first drafts.
I reviewed every file, ran the app and the tests, and fixed what broke.
When something did not match what I wanted, I changed it or had it redone.
The limits above are things I ran into while testing, not guesses.

## Admin-only cleanup

`DELETE /api/admin/bookings/{ref}`, `DELETE /api/admin/orders/{ref}` and
`DELETE /api/admin/users/{id}` remove a test or spam row for good (cancelling keeps the
record). All three need a valid admin session; deleting a customer detaches their bookings
and orders rather than erasing the sales history.
