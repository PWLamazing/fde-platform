"""Run a disposable P7 demonstration with synthetic identities/documents."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from .service import KnowledgeStore, Principal, Denied


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report',type=Path,required=True)
    args=parser.parse_args()
    with TemporaryDirectory(prefix='fde-p7-demonstration-') as temporary:
        root=Path(temporary); source=root/'published'; source.mkdir()
        owner, reader, reviewer, guest=[Principal(i,'synthetic-'+str(i)) for i in range(1,5)]
        roles={1:50,2:20,3:40,4:0}
        store=KnowledgeStore(root/'p7.sqlite',roots={'fixtures':source},
                             authorization=lambda who, project: roles.get(who.user_id,0) if project==100 else 0)
        for name,text in [('current.md','Delivery: manual approval'),('disagreement.md','Delivery: automatic approval')]:
            (source/name).write_text(text,encoding='utf-8')
            store.register(owner,project=100,root='fixtures',path=name,version='synthetic-v1',acl=[1,2,3],published=True)
        answer=store.answer(reader,project=100,question='Delivery')
        pending=store.enqueue(reader,answer_id=answer['id'],reviewer=3)
        denied=False
        try: store.answer(guest,project=100,question='Delivery')
        except Denied: denied=True
        report={'schema':1,'mode':'disposable-synthetic-prototype',
                'answer':answer,'pending_decisions':len(store.queue(reviewer,100)),
                'decision_state':store.queue(reviewer,100)[0]['state'],'guest_denied':denied,
                'real_product_decisions':0,'production_authentication_connected':False,
                'side_effects':{'p3_database_write':False,'model_call':False,'feishu_send':False,
                                'gitlab_write':False,'jenkins_trigger':False}}
        args.report.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(json.dumps({'classification':answer['classification'],'citations':len(answer['citations']),
                          'confirmation':'pending','guest_denied':denied,'real_product_decisions':0}))


if __name__=='__main__':
    main()
