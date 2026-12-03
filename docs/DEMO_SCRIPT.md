# Demo video script (≤ 5 min, no voice; on-screen captions)

Setup before recording: server running (`python -m server.live.run --port 3507`), admin token pasted in
the Control Room on the laptop, a phone (or browser in phone mode) on the Book page. Screen recorder at 1080p.
Captions: white text on a dark bar, bottom third, 2–3 s each.

| Time | Shot | On screen | Caption |
|---|---|---|---|
| 0:00–0:15 | Title | Book page on phone + Control Room on laptop side by side | "Real-Time Booking System — CSL559, sub-theme 5: booking simulator and trace analysis" |
| 0:15–0:45 | 1. Real data | Simulator Lab → Trace Analysis tab (requests per week, cancellations); then Book page tier cards | "All load comes from 119,390 real hotel bookings (Antonio et al. 2019)" · "Tiers = real room types, prices = median real ADR" · "Payment latency is the only modelled quantity" |
| 0:45–1:45 | 2. Phone booking | Control Room: create sale (virtual queue, 60 seats, G=4). Phone: Join → queue position → seat held with countdown → tick "make this payment fail" → Pay → failed, attempts left 2 → Pay → Confirmed ticket with booking id. Cut to Control Room: Sold 1/60 | "Join the queue" · "Seat held for 60 s" · "A seat is confirmed ONLY after successful payment" · "Failed payment: seat still held, 2 attempts left" · "Confirmed — the Control Room sees it live" |
| 1:45–2:45 | 3. Surge replay | Control Room: "Replay real surge" (peak day, 2,509 real requests, 150 s). KPIs climb: queue, gateways busy 8/8, p95 wait, throughput chart; phone joins during the surge | "Replaying the real peak creation day through the live API" · "2,509 async clients, each a real booking" · "Humans can book during the surge" |
| 2:45–3:15 | 4. Consistency zeros | Zoom on the consistency panel during and after the surge | "10 invariant counters: oversell, double booking, confirm without payment, late payment not refunded…" · "All stay 0" |
| 3:15–4:05 | 5. Compare + validation | Compare page: table and bars for the 4 modes, headline sentence; validation table | "Same real trace, 4 modes, run live" · "DES prediction vs live replay" · "Identical per-request outcomes in virtual time (tested)" |
| 4:05–4:45 | 6. Trace analysis | Trace Analysis page for the surge sale: requests over time, queue length, payment outcomes, fill curve, waits by cohort, Jain index, audit zeros; click events.csv | "Every chart is derived from the sale's event log" · "Fairness over real customer types" · "Download the trace as CSV" |
| 4:45–5:00 | Close | Architecture diagram | "Actor per sale · SQLite event log · one worker by design · code: repository README" |
