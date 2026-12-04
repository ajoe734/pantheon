import json,os,datetime
from services.consultation.client import ConsultationServiceClient
from services.persona.persona_cycle_controller import CycleOwners
from services.service_token_file import configured_service_token
p={'tenant_id':'tenant-dev','persona_id':'persona-2448c7053e33ea48da47'}
c=ConsultationServiceClient(base_url=os.environ['PANTHEON_CONSULTATION_API_URL'],token=configured_service_token('CONSULTATION_SERVICE_TOKEN',os.environ),tenant_id=p['tenant_id'],service_actor='persona:'+p['persona_id'])
o=CycleOwners(None,None)
t=o._action_payload(o._action_http(p,'/api/research/tickets/rt-action-978778a2e816de5292558b64c31fb79e'))
meetings=[]
for mid in ['mtg-dab680d691cfab61','mtg-1c19d48e07b2e695']:
 m=c.get_meeting(mid,max_response_bytes=1048576)
 assert m['tenant_id']==p['tenant_id'] and m['meeting_id']==mid
 case=m['case_file']
 groups={}
 for g,v in case['groups'].items():
  items=[i for i in v.get('items',[]) if i.get('kind') in ['strategy_pool','member_virtual_book','registry_entry'] or i.get('item_id') in t['meeting_action']['source_refs']]
  assert all(i.get('memory_layer')!='persona_private' and i.get('visibility')!='private' for i in items)
  if items: groups[g]={'items':items}
 meetings.append({**{k:m.get(k) for k in ['meeting_id','tenant_id','status','meeting_type','meeting_series','test_only','is_test']},'case_file':{k:case[k] for k in ['case_file_id','digest','subject'] if k in case}|{'groups':groups},'prior_actions':[a for a in m.get('prior_actions',[]) if a.get('action_id')==t['ticket_id']],'synthesis':{'action_reviews':[a for a in m.get('synthesis',{}).get('action_reviews',[]) if a.get('action_id')==t['ticket_id']]}})
print(json.dumps({'read_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'scope':'GET-only public source projection; no model, submit, edit or return','ticket':{k:t[k] for k in ['ticket_id','action_id','tenant_id','owner','revision','action_state','required_actor','meeting_action','review_decision','evidence_refs']},'meetings':meetings,'prior_notes':[o._action_payload(o._action_http(p,'/api/research/notes/'+r['artifact_id'])) for r in t['evidence_refs'] if r['kind']=='research_note']},ensure_ascii=False,indent=2))
