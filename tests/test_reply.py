"""Reply request boundary tests. All identities and journals are synthetic."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import mail_sender
import native_host
import server


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1000.0
        self.j = mail_sender.SendJournal(Path(self.tmp.name)/'private'/'send.db', clock=lambda:self.now)
        self.identities = [{'id':'id1','email':'sender@example.com','account_id':'account1'}]
        self.accounts = [{'id':'account1','type':'pop3','name':'Synthetic account'}, {'id':'local1','type':'none','name':'Local folders'}]
        self.context = dict(message_id='original@example.test', account_id='local1', identity_id='id1', mode='reply_all')
        self.payload = dict(to=['one@example.com'],cc=['copy@example.com'],bcc=[],
                            subject='Re: approved',body='Approved text\nSignature',from_email='sender@example.com',reply=self.context)

    def ready(self, features=None):
        native_host.dispatch(dict(op='poll',identities=self.identities,accounts=self.accounts,
                                  features=features if features is not None else ['reply_v1'],accept=False), self.j)

    def test_editor_attachment_claim_and_approval(self):
        import hashlib
        f = Path(self.tmp.name)/'测试.txt'
        f.write_bytes(b'abc')
        files = [dict(path=str(f), sha256=hashlib.sha256(b'abc').hexdigest())]
        def preview(key='files', approved=None):
            return self.j.native_reply(key,self.payload,files,dict(quote=True,signature=True),approved)
        self.ready(['reply_v1','reply_preview_v1','attachments_v1'])
        with self.assertRaises(ValueError):
            preview()
        self.ready(['reply_v1','reply_preview_v1','attachments_v1','reply_preview_files_v1'])
        self.assertEqual(preview()['status'],'preview_pending')
        self.assertIsNone(self.j.claim())
        self.assertIsNone(self.j.claim_preview())
        job = self.j.claim_preview(True)
        meta = job['payload']['attachments']
        self.assertNotIn(str(f),json.dumps(job))
        chunk = dict(request_id='files',claim_token=job['claim_token'],index=0,offset=0)
        with self.assertRaises(ValueError):
            native_host.dispatch(dict(chunk,op='attachment'),self.j)
        self.assertEqual(native_host.dispatch(dict(chunk,op='preview_attachment'),self.j)['data_base64'],'YWJj')
        result = dict(body='ok',body_format='plain',source_sha256='a'*64,verified_attachments=meta)
        self.j.finish_preview('files',job['claim_token'],result)
        with self.assertRaises(ValueError):
            native_host.dispatch(dict(chunk,op='preview_attachment'),self.j)
        review = preview()
        self.assertEqual(review['verified_attachments'],meta)
        f.write_bytes(b'xyz')
        with self.assertRaises(ValueError):
            preview(approved=review['preview_sha256'])
        self.assertIsNone(self.j.claim())
        f.write_bytes(b'abc')
        preview('invalid')
        job = self.j.claim_preview(True)
        self.j.finish_preview('invalid',job['claim_token'],dict(result,verified_attachments=[]))
        self.assertEqual(preview('invalid')['status'],'preview_failed')
        preview('timeout')
        self.now += 61
        self.assertIsNone(self.j.claim_preview(True))
        with self.j.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM preview_files').fetchone()[0],0)

    def test_self_policy_preview_approval_and_identity_drift(self):
        self.identities.append(dict(id='id2',email='Other@example.com',account_id='account1'))
        args=dict(to=['one@example.com','sender@example.com'],cc=['other@example.com','copy@example.com'],
                  bcc=['other@example.com'],subject='Re: test',body='ok',from_email='sender@example.com',
                  idempotency_key='self',source_message_id='original@example.test',source_account_id='local1',identity_id='id1')
        features=['reply_v1','reply_preview_v1','reply_self_v1']
        with patch.object(mail_sender,'JOURNAL',self.j):
            self.ready(features[:-1])
            with self.assertRaises(ValueError):
                server.reply_email(**args)
            self.ready(features)
            with self.assertRaises(ValueError):
                server.reply_email(**(args|dict(to=['sender@example.com'])))
            self.assertEqual(server.reply_email(**args)['status'],'preview_pending')
            self.assertIsNone(self.j.claim_preview())
            job=self.j.claim_preview(self_supported=True)
            self.assertEqual(job['payload']['cc'],['copy@example.com'])
            excluded=['other@example.com','sender@example.com']
            self.j.finish_preview('self',job['claim_token'],dict(body='ok',body_format='plain',
                                  source_sha256='a'*64,excluded_self_addresses=excluded))
            view=server.reply_email(**args)
            self.assertEqual(view['excluded_self_addresses'],excluded)
            self.assertEqual(view['to'],['one@example.com'])
            self.assertEqual(view['bcc'],args['bcc'])
            self.assertNotIn('identity_addresses',view)
            args['approved_preview_sha256']=view['preview_sha256']
            with self.assertRaises(ValueError):
                server.reply_email(**args,exclude_self=False)
            self.identities.pop()
            self.ready(features)
            with self.assertRaises(ValueError):
                server.reply_email(**args)
            self.assertIsNone(self.j.claim())
            self.identities.append(dict(id='id2',email='Other@example.com',account_id='account1'))
            self.ready(features)
            self.assertEqual(server.reply_email(**args)['status'],'pending')
            self.assertIsNone(self.j.claim(features[:-1]))
            sent=self.j.claim()['payload']
            for field in ('to','cc','bcc','excluded_self_addresses','exclude_self'):
                self.assertEqual(sent[field],view[field])

    def test_full_requires_final_scope_or_explicit_preservation(self):
        self.ready(['reply_v1','reply_self_v1'])
        args=dict(to=['one@example.com'],cc=['sender@example.com'],subject='Re: test',body='ok',
                  from_email='sender@example.com',idempotency_key='exact',source_message_id='original@example.test',
                  source_account_id='local1',identity_id='id1',body_mode='full')
        with patch.object(mail_sender,'JOURNAL',self.j):
            with self.assertRaises(ValueError):
                server.reply_email(**args)
            server.reply_email(**args,exclude_self=False)
            self.assertEqual(self.j.claim()['payload']['cc'],args['cc'])

    def test_preview_is_not_a_send_and_approval_is_bound(self):
        self.ready(['reply_v1','reply_preview_v1','reply_self_v1'])
        args=dict(to=self.payload['to'],cc=self.payload['cc'],subject='Re: test',body='收到',
                  from_email=self.payload['from_email'],idempotency_key='p',source_message_id='original@example.test',
                  source_account_id='local1',identity_id='id1')
        with patch.object(mail_sender,'JOURNAL',self.j):
            self.assertEqual(server.reply_email(**args)['status'],'preview_pending')
            self.assertIsNone(self.j.claim())
            job=native_host.dispatch(dict(op='preview_poll',self_supported=True),self.j)
            self.assertEqual(job['payload']['preview_options'],dict(quote=True,signature=True))
            result=dict(body='收到\\n张三\\n> 历史',body_format='plain',source_sha256='a'*64,excluded_self_addresses=[])
            native_host.dispatch(dict(op='preview_complete',request_id='p',claim_token=job['claim_token'],result=result),self.j)
            preview=server.reply_email(**args)
            self.assertEqual(preview['body'],result['body'])
            for change in [dict(to=['other@example.com']),dict(body='changed'),dict(include_signature=False),
                           dict(body_mode='full'),dict(approved_preview_sha256='b'*64)]:
                with self.assertRaises(ValueError):
                    server.reply_email(**(args|change))
            self.assertIsNone(self.j.claim())
            args.update(approved_preview_sha256=preview['preview_sha256'])
            for _ in range(2):
                self.assertEqual(server.reply_email(**args)['status'],'pending')
            self.assertIsNone(self.j.claim(['reply_v1']))
            self.assertEqual(self.j.claim()['payload']['body'],result['body'])
            self.assertIsNone(self.j.claim())

    def test_native_capabilities_expose_account_ids_without_guessing(self):
        self.ready()
        caps = self.j.capabilities()
        self.assertEqual(caps['accounts'],self.accounts)
        self.assertEqual(caps['identities'],self.identities)
        self.assertIn('reply_v1',caps['features'])

    def test_reply_requires_new_extension_and_current_source_identity(self):
        for features,changes in [([],{}),(['reply_v1'],{'identity_id':'wrong'}),
                                 (['reply_v1'],{'account_id':'missing'})]:
            with self.subTest(features=features,changes=changes):
                self.ready(features)
                with self.assertRaises(ValueError):
                    self.j.enqueue('reply', {**self.payload,'reply':{**self.context,**changes}})
                self.assertEqual(self.j.status('reply')['status'],'not_found')

    def test_context_reaches_claim_and_is_immutable_across_retries(self):
        self.ready()
        first = self.j.enqueue('reply', self.payload)
        self.assertEqual(first['status'],'pending')
        claim = self.j.claim()
        self.assertEqual(claim['payload']['reply'], self.context)
        self.assertEqual(claim['payload']['identity_account_id'],'account1')
        self.assertIsNone(self.j.claim())
        # Angle brackets represent the same RFC Message-ID, but no other context may change.
        self.assertEqual(self.j.enqueue('reply',{**self.payload,'reply':{**self.context,'message_id':'<original@example.test>'}})['status'],'sending')
        for changes in ({'message_id':'other@example.test'},{'mode':'reply_sender'},
                        {'account_id':'account1'},{'identity_id':'id2'}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError,'different'):
                self.j.enqueue('reply',{**self.payload,'reply':{**self.context,**changes}})
        for changes in ({'to':['other@example.com']},{'cc':[]},{'bcc':['hidden@example.com']},
                        {'body':'changed'},{'body_format':'html'}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError,'different'):
                self.j.enqueue('reply',{**self.payload,**changes})
        self.now += 301
        self.assertEqual(self.j.enqueue('reply',self.payload)['status'],'unknown')
        self.assertIsNone(self.j.claim())

    def test_downgraded_extension_cannot_claim_reply(self):
        self.ready()
        self.j.enqueue('reply', self.payload)
        self.assertIsNone(self.j.claim(features=[]))
        self.assertEqual(self.j.status('reply')['status'],'pending')
        self.assertIsNotNone(self.j.claim(features=['reply_v1']))

    def test_completed_failed_or_unknown_reply_is_never_requeued(self):
        for status in ('failed','unknown'):
            self.ready()
            self.j.enqueue(status,self.payload)
            claim = self.j.claim()
            self.j.complete(status,claim['claim_token'],{'status':status,'error':'synthetic outcome'})
            self.assertEqual(self.j.enqueue(status,self.payload)['status'],status)
            self.assertIsNone(self.j.claim())

    def test_invalid_source_ids_modes_and_draft_reply_fail_before_queue(self):
        for changes in ({'message_id':''},{'message_id':'locator-1'}, {'message_id':'id@example.test\r\nBcc: other@example.com'},
                        {'message_id':'<broken@example.test'}, {'account_id':''}, {'identity_id':'bad\n'},
                        {'mode':'new'}, {'extra':'unexpected'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.j.enqueue('invalid',{**self.payload,'reply':{**self.context,**changes}})
        with self.assertRaisesRegex(ValueError,'send only'):
            self.j.enqueue('invalid',self.payload,action='draft')
        self.assertFalse(self.j.path.exists())

    def test_message_id_rejects_every_c0_and_del_character(self):
        for code in (*range(32),127):
            for value in (f'original{chr(code)}@example.test',f'original@example{chr(code)}.test'):
                with self.subTest(code=code,value=repr(value)), self.assertRaises(ValueError):
                    self.j.enqueue('invalid',{**self.payload,'reply':{**self.context,'message_id':value}})
        for value in ('original@example.test','<original@example.test>','part+tag.123@example.test'):
            with self.subTest(value=value):
                actual = mail_sender.validate_reply({**self.context,'message_id':value})
                self.assertEqual(actual['message_id'],value.strip('<>'))
        self.assertFalse(self.j.path.exists())

    def test_mcp_tool_exposes_and_enqueues_explicit_context(self):
        self.ready(['reply_v1','reply_self_v1'])
        tool = next(t for t in server.create_mcp('direct_send')._tool_manager.list_tools() if t.name == 'reply_email')
        self.assertTrue({'source_message_id','source_account_id','identity_id','idempotency_key'} <= set(tool.parameters['required']))
        with patch.object(mail_sender,'JOURNAL',self.j):
            server.reply_email(to=self.payload['to'],cc=self.payload['cc'],subject=self.payload['subject'],
                               body=self.payload['body'],from_email=self.payload['from_email'],body_mode='full',idempotency_key='mcp-reply',
                               source_message_id='<original@example.test>',source_account_id='local1',identity_id='id1')
        self.assertEqual(self.j.claim()['payload']['reply'],self.context)

    def test_legacy_digest_and_heartbeat_remain_compatible(self):
        legacy = {key:value for key,value in self.payload.items() if key != 'reply'}
        self.j.heartbeat([{'id':'id1','email':'sender@example.com'}])
        self.j.enqueue('legacy',legacy)
        with self.j.db() as db:
            stored = db.execute('SELECT digest FROM sends WHERE id=?',('legacy',)).fetchone()[0]
        self.assertEqual(stored,mail_sender.SendJournal._digest(legacy))
        self.assertEqual(self.j.enqueue('legacy',legacy)['status'],'pending')
        self.assertEqual(self.j.capabilities()['accounts'],[])


if __name__ == '__main__':
    unittest.main()
