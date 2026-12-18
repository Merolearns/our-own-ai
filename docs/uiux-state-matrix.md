# UI/UX state matrix (Dec 17, 2026)
Surfaces x states: welcome/pricing/done-for-you/signup/chat/staff leads/tickets/calendar
- Loading: skeleton class + aria-busy button progress (transitions kit)
- Empty: leads/tickets queues show empty copy; calendar returns []
- Error: flash Ruby border+text, custom 404, paused-agent plain page
- Success: flash confirm, consent recorded, publish gate result
- Disabled: publish blocked on eval fail, billing off states plainly
Invariants: one CTA per marketing page, price headline, no fake claims,
focus-visible ring, reduced-motion, no blue tap flash, AAA button contrast.
Screenshot critique: PSI mobile 100/100 Dec 13; keyboard pass Dec 12.
