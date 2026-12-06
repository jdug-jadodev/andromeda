import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import conversation_voice as voice


class ConversationVoiceTests(unittest.TestCase):
    def test_memory_is_bounded_and_independent_from_bot_activity(self):
        clock = [100000]; memory = voice.ShortMemory(lambda: clock[0])
        memory.messages('hola')
        for n in range(27): memory.commit(str(n), 'respuesta')
        self.assertEqual(len(memory.pairs), 24)
        self.assertEqual(memory.pairs[0][0]['content'], '3')
        clock[0] += 3599999
        memory.commit('más', 'sí')
        clock[0] += 1
        self.assertEqual(len(memory.messages('otro')), 2)

    def test_memory_messages_are_copies(self):
        memory = voice.ShortMemory(lambda: 1000); memory.commit('dato', 'texto')
        messages = memory.messages('hola'); messages[1]['content'] = 'changed'
        self.assertEqual(memory.pairs[0][0]['content'], 'dato')

    def test_audio_alignment_maps_to_capture_clock_not_arrival(self):
        timeline = voice.AudioTimeline()
        timeline.add(100020, b'\0' * 640); timeline.add(100040, b'\0' * 640)
        self.assertEqual(timeline.speech_end({'result': [{'end': .03}]}), 99830)
        with self.assertRaises(ValueError): timeline.speech_end({})
        with self.assertRaises(ValueError): timeline.speech_end({'result': [{'end': 8}]})

    def test_audio_alignment_retains_capture_gaps(self):
        timeline = voice.AudioTimeline()
        timeline.add(100020, b'\0' * 640); timeline.add(102040, b'\0' * 640)
        self.assertEqual(timeline.speech_end({'result': [{'end': .04}]}), 101840)

    def test_frame_pump_preserves_partial_and_multiple_frames(self):
        connection = Mock(); first = struct.pack('!BI', 3, 2) + b'{}'
        connection.recv.side_effect = [first[:3], first[3:] + first, socket.timeout(), b'']
        pump = voice.FramePump(connection)
        self.assertEqual(pump.poll(), []); self.assertEqual(pump.poll(), [(3, b'{}')] * 2)
        self.assertEqual(pump.poll(), [])
        with self.assertRaises(EOFError): pump.poll()

    def test_frame_pump_rejects_unbounded_length(self):
        connection = Mock(); connection.recv.return_value = struct.pack('!BI', 4, 5000)
        with self.assertRaises(ValueError): voice.FramePump(connection).poll()

    def test_hello_deadline_cannot_be_renewed_with_partial_bytes(self):
        clock = [1000]; connection = Mock()
        def recv(length): clock[0] += 1000; return b'\x01'
        connection.recv.side_effect = recv
        with patch.object(voice, 'now_ms', side_effect=lambda: clock[0]):
            with self.assertRaises(TimeoutError): voice.read_hello(connection, 5000)
        self.assertEqual(connection.recv.call_count, 4)

    def test_hello_is_bounded_and_json_object_only(self):
        connection = Mock(); connection.recv.side_effect = [struct.pack('!BI', 1, 2), b'{}']
        with patch.object(voice, 'now_ms', return_value=1000): self.assertEqual(voice.read_hello(connection, 2000), {})
        for kind, size, body in [(1, 131073, b''), (3, 2, b'{}'), (1, 2, b'[]')]:
            connection.recv.side_effect = [struct.pack('!BI', kind, size), body]
            with self.subTest(kind=kind, size=size, body=body), patch.object(voice, 'now_ms', return_value=1000):
                with self.assertRaises(ValueError): voice.read_hello(connection, 2000)

    def test_output_guard_rejects_calls_truncation_and_obvious_false_claims(self):
        for message, reason in [({'content': 'Hola'}, 'length'),
                ({'content': 'Hola', 'tool_calls': [{}]}, 'stop'),
                ({'content': '{"name":"create_timer","arguments":{"seconds":10}}'}, 'stop'),
                ({'content': '<|tool_call_start|>create_timer(seconds=10)<|tool_call_end|>'}, 'stop'),
                ({'content': 'He creado un temporizador.'}, 'stop'),
                ({'content': '¡Claro! Estoy programando un temporizador con una duración de 30 minutos.'}, 'stop'),
                ({'content': 'Te avisaré en diez segundos.'}, 'stop'),
                ({'content': 'La alarma está programada y lista.'}, 'stop')]:
            with self.subTest(message=message), self.assertRaises(ValueError): voice.conversational_reply(message, reason)

    def test_normal_reply_is_not_rewritten_or_replaced(self):
        text = 'No puedo crear temporizadores en esta prueba; solo converso.'
        self.assertEqual(voice.conversational_reply({'content': text}, 'stop'), text)

    def make_model(self, directory, clock=lambda: 100000):
        path = Path(directory) / 'key'; path.write_text('x' * 32)
        return voice.ConversationModel(path, owned=Mock(), clock=clock)

    def test_real_token_budget_drops_whole_pairs_and_has_no_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            model = self.make_model(directory)
            model.memory.commit('one', 'answer one'); model.memory.commit('two', 'answer two')
            requests = []
            def post(path, body, deadline):
                requests.append((path, body, deadline))
                if path == '/apply-template': return {'prompt': str(len(body['messages']))}
                if path == '/tokenize': return {'tokens': [1] * (1600 if body['content'] == '6' else 1500)}
                return {'choices': [{'message': {'content': 'Hola.'}, 'finish_reason': 'stop'}]}
            with patch.object(model, 'post', side_effect=post):
                deadline = model.start('question', 99000, 400000); model.thread.join(2)
            self.assertTrue(model.done.is_set()); self.assertIsNone(model.error); self.assertEqual(model.result, 'Hola.')
            self.assertEqual(deadline, 122000); self.assertTrue(all(row[2] == deadline for row in requests))
            final = requests[-1][1]
            self.assertEqual([m['role'] for m in final['messages']], ['system', 'user', 'assistant', 'user'])
            self.assertEqual(final['messages'][1]['content'], 'two')
            self.assertEqual(final['max_tokens'], 96); self.assertNotIn('tools', final)
            self.assertEqual(model.context_metrics, {'history_pairs_available': 2,
                'history_pairs_used': 1, 'history_pairs_trimmed': 1,
                'history_turns_available': 2, 'history_turns_used': 1, 'history_turns_trimmed': 1,
                'input_tokens': 1500, 'input_token_budget': 1536})

    def test_four_public_turns_reach_generation_with_both_earlier_questions(self):
        questions = ['¿Qué es una estrella?', '¿Qué es un planeta?',
                     '¿Recuerdas las dos preguntas anteriores?', '¿Cuáles fueron?']
        # The deliberately bad replies are test doubles, not evidence that LFM
        # generated them. A semantic failure must not be "fixed" by rewriting history.
        answers = ['Una estrella emite luz.', 'Un planeta orbita una estrella.',
                   'Sí, las recuerdo.', 'No las recuerdo.']
        prompts = []
        with tempfile.TemporaryDirectory() as directory:
            model = self.make_model(directory)
            def post(path, body, deadline):
                if path == '/apply-template': return {'prompt': 'public fixture'}
                if path == '/tokenize': return {'tokens': list(range(256))}
                prompts.append(json.loads(json.dumps(body['messages'])))
                return {'choices': [{'message': {'content': answers[len(prompts) - 1]}, 'finish_reason': 'stop'}]}
            with patch.object(model, 'post', side_effect=post):
                for question in questions:
                    model.start(question, 99000, 400000); model.thread.join(2)
                    self.assertIsNone(model.error); self.assertTrue(model.done.is_set())
                    model.memory.commit(question, model.result)
            self.assertEqual([len(messages) for messages in prompts], [2, 4, 6, 8])
            self.assertEqual([m['content'] for m in prompts[-1] if m['role'] == 'user'], questions)
            self.assertEqual([m['content'] for m in prompts[-1] if m['role'] == 'assistant'], answers[:3])
            self.assertEqual(model.context_metrics['history_pairs_used'], 3)
            self.assertEqual(model.context_metrics['history_pairs_trimmed'], 0)

    def test_current_utterance_cannot_overflow_context(self):
        with tempfile.TemporaryDirectory() as directory:
            model = self.make_model(directory)
            with patch.object(model, 'post', side_effect=[{'prompt': 'x'}, {'tokens': [1] * 1537}]) as post:
                model.start('question', 99000, 400000); model.thread.join(2)
            self.assertEqual(model.error, 'ValueError'); self.assertIsNone(model.result); self.assertEqual(post.call_count, 2)

    def test_global_deadline_is_not_reset_by_new_inference_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            model = self.make_model(directory)
            with patch.object(model, 'post', side_effect=TimeoutError):
                deadline = model.start('question', 80000, 400000); model.thread.join(2)
            self.assertEqual(deadline, 106500)
            with patch.object(model, 'post', side_effect=TimeoutError):
                deadline = model.start('question', 99000, 110000); model.thread.join(2)
            self.assertEqual(deadline, 108500)

    def test_cancel_stops_owned_process_and_discards_racing_reply(self):
        entered = threading.Event(); released = threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            model = self.make_model(directory)
            def post(path, body, deadline):
                if path == '/apply-template': return {'prompt': 'x'}
                if path == '/tokenize': return {'tokens': [1]}
                entered.set(); released.wait(2)
                return {'choices': [{'message': {'content': 'Hola.'}, 'finish_reason': 'stop'}]}
            with patch.object(model, 'post', side_effect=post):
                model.start('question', 99000, 400000); self.assertTrue(entered.wait(1))
                model.owned.stop.side_effect = released.set
                model.cancel()
            model.owned.stop.assert_called_once(); self.assertIsNone(model.result); self.assertFalse(model.thread.is_alive())

    def run_session(self, steps, *, ready=True, transcripts=None, answer='Hola.', entry=None, timer_trial=False, assistant_tools=False, guided_agenda=False, answers=None, continuous_voice=False, wake_on_pcm=False, initial_ms=100000, memory_setup=None,alarm_lifecycle=False,confirmed_volume=False,reminder_read=False,reminder_clarification=False,reminder_deletion=False,conversation_store=None,context_id=None,single_turn=False):
        clock = [initial_ms]; events = []
        model = Mock(result=answer, error=None, context_metrics={})
        model.cancel_generation.return_value = True
        model.purge_cache.return_value = True
        model.memory = voice.ShortMemory(lambda: clock[0]); model.done = threading.Event()
        if memory_setup is not None: memory_setup(model.memory,clock)
        model.observed_contexts = []
        def start(text, speech_end, *_):
            model.done.clear()
            model.result = answers[len(model.observed_contexts)] if answers is not None else answer
            model.observed_contexts.append(model.memory.messages(text, activity_ms=speech_end))
            if (ready[len(model.observed_contexts)-1] if isinstance(ready,list) else ready): model.done.set()
            return clock[0]+23000 if continuous_voice else 123000
        model.start.side_effect = start
        detector = Mock(model=object()); detector.accept_pcm.return_value = wake_on_pcm
        recognizer = Mock(); recognizer.AcceptWaveform.return_value = True
        recognizer.Result.side_effect = [json.dumps({'text': text, 'result': [{'end': .02}]})
                                         for text in (transcripts or ['hola'])]
        vosk = types.SimpleNamespace(KaldiRecognizer=Mock(return_value=recognizer), SetLogLevel=Mock())
        iterator = iter(steps)
        def poll():
            try: at, frames = next(iterator)
            except StopIteration: raise EOFError()
            clock[0] = at
            return frames(events) if callable(frames) else frames
        pump = Mock(); pump.poll.side_effect = poll
        with patch.dict(sys.modules, vosk=vosk), patch.object(voice, 'now_ms', side_effect=lambda: clock[0]), \
                patch.object(voice, 'FramePump', return_value=pump), patch.object(voice, 'send_event', side_effect=lambda c, e: events.append(e)), \
                patch.object(voice.time, 'time', return_value=1792328400):
            voice.session(Mock(), detector, model, 0 if continuous_voice else 90, lambda: True, 'synthetic_pcm', entry=entry(clock) if entry else None,
                          timer_trial=timer_trial, assistant_tools=assistant_tools, guided_agenda=guided_agenda,continuous_voice=continuous_voice,alarm_lifecycle=alarm_lifecycle,confirmed_volume=confirmed_volume,reminder_read=reminder_read,reminder_clarification=reminder_clarification,reminder_deletion=reminder_deletion,
                          conversation_store=conversation_store, context_id=context_id, single_turn=single_turn)
        return events, model

    @staticmethod
    def control(action, **kwargs):
        return 3, json.dumps(dict(action=action, **kwargs)).encode()

    @staticmethod
    def pcm(at): return 4, struct.pack('!Q', at) + b'\0' * 640

    def utterance(self):
        return [(100000, [self.control('activate')]), (100020, [self.pcm(100020)])]

    def ack_last(self, events):
        event = next(e for e in reversed(events) if e['type'] == 'say')
        return [self.control('tts_started', turn_id=event['turn_id'], at_ms=event['speech_end_ms'] + 1180),
                self.control('tts_done', turn_id=event['turn_id'])]

    @staticmethod
    def voice_entry(clock):
        old = voice.ShortMemory(lambda: clock[0]); old.last_human = 99000
        old.commit('hablamos de luces', 'Respuesta anterior pública.')
        return voice.ConversationEntry({'a' * 32: old}, 'b' * 32, lambda: clock[0])

    def test_voice_entry_normal_question_continues_the_recent_chat(self):
        events, model = self.run_session(self.utterance(), entry=self.voice_entry)
        selected = next(e for e in events if e['type'] == 'context_selected')
        self.assertEqual(selected['selection'], 'resume'); self.assertEqual(selected['restored_turns'], 1)
        self.assertEqual(model.observed_contexts[0][1]['content'], 'hablamos de luces')

    def test_voice_entry_search_and_yes_restore_before_followup_generation(self):
        steps = self.utterance() + [(101000, self.ack_last), (103020, [self.pcm(103020)]),
                                   (104000, self.ack_last), (106020, [self.pcm(106020)])]
        events, model = self.run_session(steps, transcripts=['recuerdas luces', 'sí', 'qué dije antes'], entry=self.voice_entry)
        selected = next(e for e in events if e['type'] == 'context_selected')
        self.assertEqual(selected['selection'], 'resume'); self.assertEqual(selected['restored_turns'], 1)
        model.start.assert_called_once()
        self.assertEqual(model.observed_contexts[0][1]['content'], 'hablamos de luces')
        self.assertNotIn('recuerdas luces', [m['content'] for m in model.observed_contexts[0]])

    def test_missing_search_and_no_close_without_creating_or_generating(self):
        steps = self.utterance() + [(101000, self.ack_last), (103020, [self.pcm(103020)]), (104000, self.ack_last)]
        events, model = self.run_session(steps, transcripts=['recuerdas cámaras', 'no'], entry=self.voice_entry)
        self.assertNotIn('context_selected', [e['type'] for e in events])
        self.assertEqual(events[-1]['type'], 'conversation_closed'); self.assertEqual(model.memory.pairs, [])
        model.start.assert_not_called()

    def test_session_has_no_executor_and_commits_only_acknowledged_spoken_pair(self):
        def acknowledge(events):
            event = next(e for e in events if e['type'] == 'say'); identity = event['turn_id']
            return [self.control('tts_done', turn_id='wrong'), self.control('tts_done', turn_id=identity),
                    self.control('tts_started', turn_id=identity, at_ms=101000),
                    self.control('tts_started', turn_id=identity, at_ms=101000),
                    self.control('tts_done', turn_id=identity), self.control('tts_done', turn_id=identity)]
        events, model = self.run_session(self.utterance() + [(101000, acknowledge)])
        self.assertEqual([e['type'] for e in events], ['ready', 'state', 'thinking', 'say', 'state'])
        self.assertEqual(events[0]['input_source'], 'synthetic_pcm'); self.assertFalse(events[0]['actions_enabled'])
        self.assertEqual(events[-1]['state'], 'command'); self.assertEqual(events[-1]['trigger'], 'followup')
        self.assertEqual(len(model.memory.pairs), 1); model.cancel.assert_called_once()

    def test_single_turn_returns_to_wake_after_one_acknowledged_reply(self):
        events, model = self.run_session(self.utterance() + [(101000, self.ack_last)], single_turn=True)
        self.assertEqual([e['type'] for e in events], ['ready', 'state', 'thinking', 'say', 'state'])
        self.assertEqual(events[-1]['state'], 'wake')
        # Ready describes the APK/backend capability contract; the say event
        # below controls whether an actual follow-up is offered for this turn.
        self.assertTrue(events[0]['followup_offer'])
        self.assertFalse(any(e.get('trigger') == 'followup' for e in events))
        self.assertFalse(next(e for e in events if e['type'] == 'say')['offered_more'])
        self.assertEqual(len(model.memory.pairs), 1)

    def test_continue_listening_only_for_pending_order_data(self):
        turn = {'automatic': False}
        idle = Mock(pending_dialogue=False, pending_confirm=None)
        waiting = Mock(pending_dialogue=True, pending_confirm=None)
        confirming = Mock(pending_dialogue=False, pending_confirm={'text': 'comprar pan'})
        self.assertFalse(voice.continue_listening(idle, turn, True))
        self.assertTrue(voice.continue_listening(waiting, turn, True))
        self.assertTrue(voice.continue_listening(confirming, turn, True))
        # Modo clásico: conserva el turno de seguimiento salvo avisos automáticos.
        self.assertTrue(voice.continue_listening(None, turn, False))
        self.assertFalse(voice.continue_listening(None, {'automatic': True}, False))

    def test_sqlite_persists_human_immediately_and_answer_only_after_tts_done(self):
        from conversation_store import ConversationStore
        with tempfile.TemporaryDirectory() as directory:
            store=ConversationStore(Path(directory)/'memory.db')
            spoken='a'*32; interrupted='b'*32
            self.assertTrue(store.create(spoken)); self.assertTrue(store.create(interrupted))
            events,_=self.run_session(self.utterance()+[(101000,self.ack_last)],conversation_store=store,context_id=spoken)
            said=next(event for event in events if event['type']=='say')
            saved=store.load(spoken)
            self.assertEqual(len(saved['turns']),1)
            self.assertEqual(saved['turns'][0]['assistant'],said['text'])

            def interrupt(values):
                event=next(item for item in values if item['type']=='say')
                return [self.control('tts_started',turn_id=event['turn_id'],at_ms=event['speech_end_ms']+1180),
                        self.control('tts_interrupted',turn_id=event['turn_id'])]
            events,_=self.run_session(self.utterance()+[(101000,interrupt)],conversation_store=store,context_id=interrupted)
            pending=store.load(interrupted)['turns']
            self.assertEqual(len(pending),1)
            self.assertNotIn('assistant',pending[0])

    def test_voice_actor_keeps_history_across_four_acknowledged_turns(self):
        questions = ['qué es una estrella', 'qué es un planeta', 'recuerdas las dos preguntas', 'cuáles fueron']
        steps = []
        def acknowledge(events):
            event = next(e for e in reversed(events) if e['type'] == 'say')
            return [self.control('tts_started', turn_id=event['turn_id'], at_ms=event['speech_end_ms'] + 1180),
                    self.control('tts_done', turn_id=event['turn_id'])]
        for n in range(4):
            start = 100000 + n * 3000
            if n == 0: steps.append((start, [self.control('activate')]))
            steps.extend([(start + 20, [self.pcm(start + 20)]),
                          (start + 1000, acknowledge)])
        with patch.object(voice, 'print') as log:
            events, model = self.run_session(steps, transcripts=questions)
        self.assertEqual([len(m) for m in model.observed_contexts], [2, 4, 6, 8])
        self.assertEqual([m['content'] for m in model.observed_contexts[-1] if m['role'] == 'user'], questions)
        self.assertEqual(len(model.memory.pairs), 4)
        self.assertEqual(len([e for e in events if e.get('trigger') == 'button']), 1)
        records = [json.loads(call.args[0]) for call in log.call_args_list]
        commits = [r for r in records if r['event'] == 'conversation_memory_commit']
        self.assertEqual([r['retained_pairs'] for r in commits], [1, 2, 3, 4])
        self.assertTrue(all('text' not in r and 'answer' not in r and 'messages' not in r for r in records))

    def test_failed_tts_is_reported_without_adding_an_unheard_answer(self):
        def failed(events):
            event = next(e for e in events if e['type'] == 'say')
            return [self.control('tts_failed', turn_id=event['turn_id'])]
        with patch.object(voice, 'print') as log:
            _, model = self.run_session(self.utterance() + [(101000, failed)])
        self.assertEqual(model.memory.pairs, [[{'role': 'user', 'content': 'hola'}]])
        records = [json.loads(call.args[0]) for call in log.call_args_list]
        skipped = [r for r in records if r['event'] == 'conversation_memory_skipped']
        self.assertEqual(skipped, [{'event': 'conversation_memory_skipped', 'source': 'synthetic_pcm',
                                   'turn_seq': 1, 'reason': 'tts_failed', 'retained_turns': 1, 'retained_pairs': 0}])

    def test_explicit_chat_close_retains_human_but_never_calls_model_or_tools(self):
        for closing in ['cierra la conversación', 'gracias']:
            with self.subTest(closing=closing):
                events, model = self.run_session(self.utterance() + [(101000, self.ack_last)], transcripts=[closing])
                self.assertEqual(events[-1]['type'], 'conversation_closed')
                self.assertEqual(events[-1]['reason'], 'explicit_close')
                self.assertEqual(events[-1]['turn_id'], events[-2]['turn_id'])
                self.assertEqual(model.memory.pairs, [[{'role': 'user', 'content': closing},
                                                      {'role': 'assistant', 'content': voice.ConversationFlow.FAREWELL}]])
                model.start.assert_not_called(); model.cancel.assert_called_once()

    def test_interruption_retains_only_human_and_continues_without_wake_or_offer(self):
        def interrupt(events):
            event = next(e for e in reversed(events) if e['type'] == 'say')
            return [self.control('tts_started', turn_id=event['turn_id'], at_ms=101000),
                    self.control('tts_interrupted', turn_id='wrong'),
                    self.control('tts_interrupted', turn_id=event['turn_id']),
                    self.control('tts_done', turn_id=event['turn_id']),
                    self.control('tts_interrupted', turn_id=event['turn_id'])]
        with patch.object(voice, 'print') as log:
            events, model = self.run_session(self.utterance() + [(101000, interrupt), (103020, [self.pcm(103020)])],
                                            transcripts=['hola', 'no'])
        self.assertEqual(model.start.call_count, 2)
        self.assertEqual(model.memory.pairs, [[{'role': 'user', 'content': 'hola'}]])
        self.assertEqual([m['role'] for m in model.observed_contexts[-1]], ['system', 'user', 'user'])
        self.assertNotIn('conversation_closed', [e['type'] for e in events])
        self.assertEqual(len([e for e in events if e.get('trigger') == 'button']), 1)
        self.assertTrue(any(e.get('trigger') == 'followup' for e in events))
        records = [json.loads(call.args[0]) for call in log.call_args_list]
        self.assertEqual([r['reason'] for r in records if r['event'] == 'conversation_memory_skipped'], ['tts_interrupted'])

    def test_interruption_requires_started_current_speech(self):
        def premature(events):
            event = next(e for e in events if e['type'] == 'say')
            return [self.control('tts_interrupted', turn_id=event['turn_id'])]
        events, model = self.run_session(self.utterance() + [(101000, premature)])
        self.assertEqual(model.memory.pairs, [])
        self.assertFalse(any(e.get('trigger') == 'followup' for e in events))

    def test_interrupted_explicit_close_still_closes_without_inventing_goodbye(self):
        def interrupted(events):
            event = next(e for e in events if e['type'] == 'say')
            return [self.control('tts_started', turn_id=event['turn_id'], at_ms=101000),
                    self.control('tts_interrupted', turn_id=event['turn_id'])]
        events, model = self.run_session(self.utterance() + [(101000, interrupted)], transcripts=['gracias'])
        self.assertEqual(events[-1]['type'], 'conversation_closed')
        self.assertEqual(model.memory.pairs, [[{'role': 'user', 'content': 'gracias'}]])

    def test_no_closes_only_after_a_completed_followup_offer(self):
        def ack(events):
            event = next(e for e in reversed(events) if e['type'] == 'say')
            return [self.control('tts_started', turn_id=event['turn_id'], at_ms=101000),
                    self.control('tts_done', turn_id=event['turn_id'])]
        steps = self.utterance() + [(101000, ack), (103020, [self.pcm(103020)]), (104000, self.ack_last)]
        events, model = self.run_session(steps, transcripts=['hola', 'no'], answer='¿Necesitas algo más?')
        self.assertEqual(events[-1]['type'], 'conversation_closed')
        self.assertEqual(events[-1]['reason'], 'declined_more'); self.assertEqual(model.start.call_count, 1)
        events, model = self.run_session(steps, transcripts=['hola', 'no'], answer='Una respuesta normal.')
        self.assertEqual(events[-1]['type'], 'conversation_closed'); self.assertEqual(model.start.call_count, 1)
        self.assertEqual(model.memory.pairs[0][1]['content'], 'Una respuesta normal.')

    def test_no_without_a_current_completed_offer_is_ordinary_conversation(self):
        events, model = self.run_session(self.utterance(), transcripts=['no'])
        self.assertNotIn('conversation_closed', [e['type'] for e in events]); model.start.assert_called_once()

    def test_farewell_without_delivery_ack_never_closes_or_enters_memory(self):
        events, model = self.run_session(self.utterance(), transcripts=['gracias'])
        self.assertEqual(events[-1]['text'], voice.ConversationFlow.FAREWELL)
        self.assertNotIn('conversation_closed', [e['type'] for e in events]); self.assertEqual(model.memory.pairs, [])

    def test_failed_farewell_closes_without_inventing_speech(self):
        def failed(events):
            event = next(e for e in events if e['type'] == 'say')
            return [self.control('tts_failed', turn_id=event['turn_id'])]
        events, model = self.run_session(self.utterance() + [(101000, failed)], transcripts=['gracias'])
        self.assertEqual(events[-1]['type'], 'conversation_closed')
        self.assertEqual(model.memory.pairs, [[{'role': 'user', 'content': 'gracias'}]])

    def test_oversized_answer_with_offer_fails_without_cutting_or_speaking(self):
        events, model = self.run_session(self.utterance(), answer='x' * 701)
        self.assertNotIn('say', [e['type'] for e in events]); self.assertEqual(model.memory.pairs, [[{'role': 'user', 'content': 'hola'}]])

    def test_failed_offer_cannot_authorize_closing_on_no(self):
        def failed(events):
            event = next(e for e in events if e['type'] == 'say')
            return [self.control('tts_failed', turn_id=event['turn_id']), self.control('activate')]
        events, model = self.run_session(self.utterance() + [(101000, failed), (103020, [self.pcm(103020)])],
                                        transcripts=['hola', 'no'], answer='¿Necesitas algo más?')
        self.assertNotIn('conversation_closed', [e['type'] for e in events]); self.assertEqual(model.start.call_count, 2)

    def test_yes_and_continued_speech_remain_ordinary_contextual_conversation(self):
        def ack(events):
            event = next(e for e in reversed(events) if e['type'] == 'say')
            return [self.control('tts_started', turn_id=event['turn_id'], at_ms=101000),
                    self.control('tts_done', turn_id=event['turn_id'])]
        events, model = self.run_session(self.utterance() + [(101000, ack), (103020, [self.pcm(103020)])],
                                        transcripts=['hola', 'sí y las luces de la sala'], answer='¿Necesitas algo más?')
        self.assertNotIn('conversation_closed', [e['type'] for e in events])
        self.assertEqual(model.observed_contexts[-1][-1]['content'], 'sí y las luces de la sala')
        self.assertEqual(model.observed_contexts[-1][-2]['content'], '¿Necesitas algo más?')

    def test_thirty_second_listen_timeout_pauses_without_forgetting_chat(self):
        events, model = self.run_session([(100000, [self.control('activate')]), (130000, [])])
        self.assertEqual(events[-1]['state'], 'wake'); self.assertNotIn('conversation_closed', [e['type'] for e in events])
        model.start.assert_not_called()

    def test_listening_window_is_announced_and_stays_open_until_thirty_seconds(self):
        # 15 s awake + 10 s drowsy + 5 s asleep on the phone face; Android must receive the same window.
        events, _ = self.run_session([(100000, [self.control('activate')]), (129900, [])])
        self.assertEqual(next(e for e in events if e['type'] == 'ready')['listen_idle_ms'], 30000)
        self.assertEqual(events[-1]['state'], 'command')

    def test_speech_tail_is_not_fed_to_a_followup_recognizer(self):
        def ack_and_echo(events):
            event = next(e for e in events if e['type'] == 'say')
            return [self.control('tts_started', turn_id=event['turn_id'], at_ms=101000),
                    self.control('tts_done', turn_id=event['turn_id']), self.pcm(101000)]
        events, model = self.run_session(self.utterance() + [(101000, ack_and_echo)], transcripts=['hola', 'gracias'])
        self.assertNotIn('conversation_closed', [e['type'] for e in events]); self.assertEqual(model.start.call_count, 1)

    def test_disconnect_during_inference_cancels_and_never_speaks(self):
        events, model = self.run_session(self.utterance(), ready=False)
        self.assertNotIn('say', [e['type'] for e in events]); model.cancel.assert_called_once()

    def test_explicit_stop_during_inference_cancels(self):
        events, model = self.run_session(self.utterance() + [(100100, [self.control('stop')])], ready=False)
        self.assertNotIn('say', [e['type'] for e in events]); model.cancel.assert_called_once()

    def test_compute_deadline_discards_even_a_ready_result(self):
        events, model = self.run_session(self.utterance() + [(124000, [])], ready=False)
        self.assertEqual(events[-1]['reason'], 'deadline'); model.cancel.assert_called_once()

    def test_reply_without_tts_ack_does_not_enter_memory(self):
        events, model = self.run_session(self.utterance())
        self.assertIn('say', [e['type'] for e in events]); self.assertEqual(model.memory.pairs, [])

    def test_late_tts_ack_terminates_without_memory(self):
        def late(events):
            event = next(e for e in events if e['type'] == 'say')
            return [self.control('tts_started', turn_id=event['turn_id'], at_ms=event['deadline_ms'] + 1)]
        events, model = self.run_session(self.utterance() + [(101000, late)])
        self.assertEqual(model.memory.pairs, []); model.cancel.assert_called_once()

    def test_stale_audio_fails_closed_and_cancels(self):
        with self.assertRaises(ValueError): self.run_session([(102000, [self.pcm(100000)])])

    def test_nonroot_owned_server_never_kills_a_reused_pid(self):
        owned = voice.OwnedInference.__new__(voice.OwnedInference); owned.start_ticks = '100'; owned.pid = 1234
        with patch.object(owned, 'identity', return_value='101'), patch.object(voice.os, 'kill') as kill:
            owned.stop(); kill.assert_not_called()

    def test_launcher_is_separate_and_does_not_open_microphone(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / 'scripts/start-andromeda-conversation.sh').read_text()
        self.assertIn('--conversation-only', script); self.assertIn('--synthetic-input', script)
        self.assertIn('chown 10218:10218 "$ROOT$PRIVATE"', script)
        self.assertIn('chmod 700 "$ROOT$PRIVATE"', script)
        self.assertNotIn('--chat', script); self.assertNotIn('am start', script)
        self.assertNotIn('ConversationAgent(', (root / 'backend/conversation_voice.py').read_text())


if __name__ == '__main__': unittest.main()
