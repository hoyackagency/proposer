"""Charts for an explicitly priced advisory block, without a delivery schedule.

Read the client-facing offer rather than the writer's internal milestone estimates.
Only direct arithmetic from the stated hours, rate and block fee is charted.
"""

import math
import re


def specs(draft) -> list[dict] | None:
    rows = {}
    for line in draft.pricing.splitlines():
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if line.strip().startswith('|') and len(cells) == 2:
            rows[cells[0].casefold()] = cells[1]
    if 'block' not in rows.get('proposal scope', '').casefold():
        return None
    hours_match = re.fullmatch(r'([\d,.]+) hours(?: across .+)?', rows.get('hours per block', ''), re.I)
    rate_match = re.fullmatch(r'\$([\d,.]+) per hour', rows.get('hourly rate', ''), re.I)
    fee_match = re.fullmatch(r'\$([\d,.]+)', rows.get('block 1 fee', ''))
    if not all((hours_match, rate_match, fee_match)):
        return []
    try:
        hours, rate, fee = (float(m[1].replace(',', '')) for m in (hours_match, rate_match, fee_match))
    except ValueError:
        return []
    if not all(math.isfinite(n) and n > 0 for n in (hours, rate, fee)) or abs(hours * rate - fee) > .005:
        return []
    def money(value):
        return f'{value:,.2f}'.rstrip('0').rstrip('.')
    source = 'Source: agreed block hours and hourly rate'
    common = {'width': 760, 'source': source}
    return [
        {**common, 'kind': 'hours', 'height': 120,
         'title': f'Block 1 provides {hours:g} hours of flexible advisory support',
         'caption': 'One shared allowance across calls, reviews, preparation, research, written recommendations and follow-up. Topic allocations are agreed as work develops.',
         'alt': f'One advisory block of {hours:g} hours; no allocation by topic or delivery dates is implied.',
         'bars': [{'label': 'Block 1 advisory allowance', 'hours': hours, 'hours_label': f'{hours:g}'}]},
        {**common, 'kind': 'block_value', 'height': 240,
         'title': f'{hours:g} hours at ${money(rate)}/hour equals ${money(fee)}',
         'caption': 'Arithmetic value of advisory hours at the agreed rate, before applicable taxes. This is not an invoice or payment schedule.',
         'alt': f'Advisory time multiplied by ${money(rate)} per hour, reaching ${money(fee)} at {hours:g} hours.',
         'hours': hours, 'fee': fee,
         'points': [{'hours': hours * i / 4, 'value': fee * i / 4} for i in range(5)]},
    ]
