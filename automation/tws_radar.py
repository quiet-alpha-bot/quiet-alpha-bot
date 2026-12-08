"""Bounded TWS activity radar: volume differences, never directional flow."""
from datetime import datetime, timezone
from decimal import Decimal
from .liquidity import FlowSnapshot, ContractFlow
from .occ import parse_occ, strike_text
from .timeutil import utcnow, to_et

class TWSActivity:
    def __init__(self,provider): self.provider=provider; self.last_error=None
    async def radar_snapshot(self,start,end):
        data,_=await self.provider.rpc('activity',start=start.isoformat(),end=end.isoformat())
        contracts={}
        for row in data.get('rows',[]):
            occ=parse_occ(row.get('symbol'))
            if not occ: continue
            at=datetime.fromtimestamp(row['last_at'],timezone.utc)
            if not start<=at<=end: continue
            flow=ContractFlow(occ.symbol,occ.strike,occ.right,premium=Decimal(str(row['estimated_value'])),
                              volume=int(row['volume']),last_at=at)
            if flow.volume>0 and flow.premium>=0: contracts[occ.symbol]=flow
        snapshot=FlowSnapshot(start,end,contracts,True,utcnow(),'TWS_WARMING_UP' if not contracts else None)
        snapshot.source='TWS'; snapshot.coverage=int(data.get('coverage',0))
        return snapshot

def activity_text(snapshot,at,opening=False):
    lines=['🦋 <b>QUIET ALPHA — رادار نشاط العقود</b>',
           '<b>SPXW · المصدر TWS</b>',
           f'فترة الرصد: {to_et(snapshot.start):%H:%M}–{to_et(snapshot.end):%H:%M} نيويورك',
           f'نطاق المتابعة: {snapshot.coverage} عقدًا قرب المؤشر · تغطية جزئية','']
    for direction in ('CALL','PUT'):
        lines.append('<b>'+direction+'</b>')
        flows=snapshot.strongest(direction)
        if not flows: lines.append('لم يُرصد نشاط جديد ضمن العقود المتابعة.')
        for flow in flows:
            lines.append(f'{strike_text(flow.strike)} · {flow.volume:,} عقد · قيمة تقديرية ${flow.premium:,.0f}')
    lines += ['', 'القيمة تقدير من تغير حجم التداول وسعر منتصف العرض والطلب؛ ليست سيولة شراء أو بيع مؤكدة.',
              'تبدأ القراءة من اتصال المصدر؛ فترات الانقطاع لا تُحتسب.']
    return '\n'.join(lines)
