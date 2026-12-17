"""PostgreSQL 판본 표, 색인, packs 판본 열과 시퀀스의 기대 카탈로그(#881).

``python tests/_version_pg_env.py --write-catalog``가 빈 시험 스키마 설치에서 만든다. 직접 고치지 않는다.
"""

CATALOG = {'indexes': {'content_revisions_content_id_version_id_key': 'CREATE UNIQUE INDEX '
                                                            'content_revisions_content_id_version_id_key ON '
                                                            'content_revisions USING btree (content_id, '
                                                            'version_id)',
             'content_revisions_pkey': 'CREATE UNIQUE INDEX content_revisions_pkey ON content_revisions '
                                       'USING btree (content_id)',
             'content_revisions_version_id_content_digest_key': 'CREATE UNIQUE INDEX '
                                                                'content_revisions_version_id_content_digest_key '
                                                                'ON content_revisions USING btree '
                                                                '(version_id, content_digest)',
             'content_sources_pkey': 'CREATE UNIQUE INDEX content_sources_pkey ON content_sources USING '
                                     'btree (content_id, ordinal)',
             'content_sources_source_id_key': 'CREATE UNIQUE INDEX content_sources_source_id_key ON '
                                              'content_sources USING btree (source_id)',
             'idx_logical_targets_forked': 'CREATE INDEX idx_logical_targets_forked ON logical_targets USING '
                                           'btree (pack_id, forked_from_id) WHERE (forked_from_id IS NOT '
                                           'NULL)',
             'idx_logical_targets_pack': 'CREATE INDEX idx_logical_targets_pack ON logical_targets USING '
                                         'btree (pack_id)',
             'idx_state_evidence_source': 'CREATE INDEX idx_state_evidence_source ON state_evidence USING '
                                          'btree (source_id)',
             'idx_version_states_content': 'CREATE INDEX idx_version_states_content ON version_states USING '
                                           'btree (content_id)',
             'idx_version_states_event': 'CREATE INDEX idx_version_states_event ON version_states USING '
                                         'btree (event_us, event_end_us, version_id COLLATE "C")',
             'idx_version_states_valid_from': 'CREATE INDEX idx_version_states_valid_from ON version_states '
                                              'USING btree ((\n'
                                              'CASE\n'
                                              "    WHEN (valid_from_kind = 'unbounded'::text) THEN "
                                              "'-4611686018427387904'::bigint\n"
                                              '    ELSE valid_from_us\n'
                                              'END), (\n'
                                              'CASE valid_from_kind\n'
                                              "    WHEN 'uncertain'::text THEN valid_from_hi_us\n"
                                              "    WHEN 'unbounded'::text THEN "
                                              "'-4611686018427387904'::bigint\n"
                                              '    ELSE valid_from_us\n'
                                              'END), version_id COLLATE "C")',
             'idx_versions_first_seq': 'CREATE UNIQUE INDEX idx_versions_first_seq ON versions USING btree '
                                       '(first_recorded_seq, version_id COLLATE "C")',
             'idx_versions_pack': 'CREATE INDEX idx_versions_pack ON versions USING btree (pack_id)',
             'idx_versions_unit_seq': 'CREATE INDEX idx_versions_unit_seq ON versions USING btree '
                                      '(logical_id COLLATE "C", jurisdiction COLLATE "C", '
                                      'first_recorded_seq)',
             'logical_targets_logical_id_pack_id_key': 'CREATE UNIQUE INDEX '
                                                       'logical_targets_logical_id_pack_id_key ON '
                                                       'logical_targets USING btree (logical_id, pack_id)',
             'logical_targets_pkey': 'CREATE UNIQUE INDEX logical_targets_pkey ON logical_targets USING '
                                     'btree (logical_id)',
             'pack_version_delete_marks_pkey': 'CREATE UNIQUE INDEX pack_version_delete_marks_pkey ON '
                                               'pack_version_delete_marks USING btree (pack_id, xact_id)',
             'record_clock_pkey': 'CREATE UNIQUE INDEX record_clock_pkey ON record_clock USING btree (id)',
             'record_tx_pkey': 'CREATE UNIQUE INDEX record_tx_pkey ON record_tx USING btree (seq)',
             'record_tx_recorded_us_key': 'CREATE UNIQUE INDEX record_tx_recorded_us_key ON record_tx USING '
                                          'btree (recorded_us)',
             'result_units_pkey': 'CREATE UNIQUE INDEX result_units_pkey ON result_units USING btree '
                                  '(logical_id, jurisdiction)',
             'state_evidence_pkey': 'CREATE UNIQUE INDEX state_evidence_pkey ON state_evidence USING btree '
                                    '(version_id, recorded_from_seq, purpose, ordinal)',
             'uq_version_states_current': 'CREATE UNIQUE INDEX uq_version_states_current ON version_states '
                                          'USING btree (version_id) WHERE (recorded_to_seq IS NULL)',
             'version_states_pkey': 'CREATE UNIQUE INDEX version_states_pkey ON version_states USING btree '
                                    '(version_id, recorded_from_seq)',
             'versions_logical_id_jurisdiction_source_key_parallel_key_ve_key': 'CREATE UNIQUE INDEX '
                                                                                'versions_logical_id_jurisdiction_source_key_parallel_key_ve_key '
                                                                                'ON versions USING btree '
                                                                                '(logical_id, jurisdiction, '
                                                                                'source_key, parallel_key, '
                                                                                'version_key)',
             'versions_pkey': 'CREATE UNIQUE INDEX versions_pkey ON versions USING btree (version_id)'},
 'packs_columns': {'incarnation': ['incarnation',
                                   'bigint',
                                   True,
                                   "nextval('pack_incarnation_seq'::regclass)"],
                   'member_gen': ['member_gen', 'bigint', True, '0']},
 'sequence': ['bigint', 1, 1, 1, False],
 'tables': {'content_revisions': {'columns': [['content_id', 'text', True, None],
                                              ['version_id', 'text', True, None],
                                              ['content_digest', 'text', True, None],
                                              ['body_digest', 'text', True, None],
                                              ['first_recorded_seq', 'bigint', True, None]],
                                  'constraints': [['content_revisions_content_id_fkey',
                                                   'FOREIGN KEY (content_id) REFERENCES '
                                                   'graph_nodes(node_id)'],
                                                  ['content_revisions_content_id_version_id_key',
                                                   'UNIQUE (content_id, version_id)'],
                                                  ['content_revisions_first_recorded_seq_fkey',
                                                   'FOREIGN KEY (first_recorded_seq) REFERENCES '
                                                   'record_tx(seq) DEFERRABLE INITIALLY DEFERRED'],
                                                  ['content_revisions_pkey', 'PRIMARY KEY (content_id)'],
                                                  ['content_revisions_version_id_content_digest_key',
                                                   'UNIQUE (version_id, content_digest)'],
                                                  ['content_revisions_version_id_fkey',
                                                   'FOREIGN KEY (version_id) REFERENCES '
                                                   'versions(version_id)']]},
            'content_sources': {'columns': [['content_id', 'text', True, None],
                                            ['ordinal', 'bigint', True, None],
                                            ['role', 'text', True, None],
                                            ['source_id', 'text', True, None],
                                            ['text_digest', 'text', True, None]],
                                'constraints': [['content_sources_check',
                                                 "CHECK (((role = 'body'::text) = (ordinal = 0)))"],
                                                ['content_sources_content_id_fkey',
                                                 'FOREIGN KEY (content_id) REFERENCES '
                                                 'content_revisions(content_id)'],
                                                ['content_sources_ordinal_check', 'CHECK ((ordinal >= 0))'],
                                                ['content_sources_pkey', 'PRIMARY KEY (content_id, ordinal)'],
                                                ['content_sources_role_check',
                                                 "CHECK ((role = ANY (ARRAY['body'::text, 'chunk'::text])))"],
                                                ['content_sources_source_id_fkey',
                                                 'FOREIGN KEY (source_id) REFERENCES doc_sources(source_id)'],
                                                ['content_sources_source_id_key', 'UNIQUE (source_id)']]},
            'logical_targets': {'columns': [['logical_id', 'text', True, None],
                                            ['pack_id', 'text', True, None],
                                            ['axis_kind', 'text', True, None],
                                            ['first_recorded_seq', 'bigint', True, None],
                                            ['forked_from_id', 'text', False, None]],
                                'constraints': [['logical_targets_axis_kind_check',
                                                 "CHECK ((axis_kind = ANY (ARRAY['valid'::text, "
                                                 "'event'::text])))"],
                                                ['logical_targets_first_recorded_seq_fkey',
                                                 'FOREIGN KEY (first_recorded_seq) REFERENCES record_tx(seq) '
                                                 'DEFERRABLE INITIALLY DEFERRED'],
                                                ['logical_targets_logical_id_fkey',
                                                 'FOREIGN KEY (logical_id) REFERENCES graph_nodes(node_id)'],
                                                ['logical_targets_logical_id_pack_id_key',
                                                 'UNIQUE (logical_id, pack_id)'],
                                                ['logical_targets_pkey', 'PRIMARY KEY (logical_id)']]},
            'pack_version_delete_marks': {'columns': [['pack_id', 'text', True, None],
                                                      ['xact_id', 'xid8', True, None]],
                                          'constraints': [['pack_version_delete_marks_pkey',
                                                           'PRIMARY KEY (pack_id, xact_id)']]},
            'record_clock': {'columns': [['id', 'bigint', True, None],
                                         ['epoch', 'text', True, None],
                                         ['last_seq', 'bigint', True, None],
                                         ['last_recorded_us', 'bigint', True, None]],
                             'constraints': [['record_clock_id_check', 'CHECK ((id = 1))'],
                                             ['record_clock_last_seq_fkey',
                                              'FOREIGN KEY (last_seq) REFERENCES record_tx(seq) DEFERRABLE '
                                              'INITIALLY DEFERRED'],
                                             ['record_clock_pkey', 'PRIMARY KEY (id)']]},
            'record_tx': {'columns': [['seq', 'bigint', True, None],
                                      ['recorded_us', 'bigint', True, None],
                                      ['recorded_by', 'text', False, None],
                                      ['channel', 'text', False, None]],
                          'constraints': [['record_tx_channel_check',
                                           "CHECK (((channel IS NULL) OR (channel = ANY (ARRAY['mcp'::text, "
                                           "'rest'::text, 'cli'::text, 'loader'::text]))))"],
                                          ['record_tx_pkey', 'PRIMARY KEY (seq)'],
                                          ['record_tx_recorded_us_key', 'UNIQUE (recorded_us)']]},
            'result_units': {'columns': [['logical_id', 'text', True, None],
                                         ['jurisdiction', 'text', True, None],
                                         ['time_zone', 'text', False, None]],
                             'constraints': [['result_units_logical_id_fkey',
                                              'FOREIGN KEY (logical_id) REFERENCES '
                                              'logical_targets(logical_id)'],
                                             ['result_units_pkey',
                                              'PRIMARY KEY (logical_id, jurisdiction)']]},
            'state_evidence': {'columns': [['version_id', 'text', True, None],
                                           ['recorded_from_seq', 'bigint', True, None],
                                           ['purpose', 'text', True, None],
                                           ['ordinal', 'bigint', True, None],
                                           ['source_id', 'text', True, None],
                                           ['offset_bytes', 'bigint', False, None],
                                           ['length_bytes', 'bigint', False, None]],
                               'constraints': [['state_evidence_ordinal_check', 'CHECK ((ordinal >= 0))'],
                                               ['state_evidence_pkey',
                                                'PRIMARY KEY (version_id, recorded_from_seq, purpose, '
                                                'ordinal)'],
                                               ['state_evidence_purpose_check',
                                                "CHECK ((purpose = ANY (ARRAY['valid_from'::text, "
                                                "'valid_to'::text, 'end'::text, 'basis'::text, "
                                                "'condition'::text, 'event'::text])))"],
                                               ['state_evidence_source_id_fkey',
                                                'FOREIGN KEY (source_id) REFERENCES '
                                                'content_sources(source_id)'],
                                               ['state_evidence_version_id_recorded_from_seq_fkey',
                                                'FOREIGN KEY (version_id, recorded_from_seq) REFERENCES '
                                                'version_states(version_id, recorded_from_seq)']]},
            'version_states': {'columns': [['version_id', 'text', True, None],
                                           ['recorded_from_seq', 'bigint', True, None],
                                           ['recorded_to_seq', 'bigint', False, None],
                                           ['content_id', 'text', True, None],
                                           ['state_digest', 'text', True, None],
                                           ['never_effective', 'bigint', True, '0'],
                                           ['valid_from_kind', 'text', False, None],
                                           ['valid_from_us', 'bigint', False, None],
                                           ['valid_from_hi_us', 'bigint', False, None],
                                           ['valid_from_precision', 'text', False, None],
                                           ['valid_from_original', 'text', False, None],
                                           ['valid_to_kind', 'text', False, None],
                                           ['valid_to_us', 'bigint', False, None],
                                           ['valid_to_hi_us', 'bigint', False, None],
                                           ['valid_to_precision', 'text', False, None],
                                           ['valid_to_original', 'text', False, None],
                                           ['end_kind', 'text', False, None],
                                           ['basis_kind', 'text', False, None],
                                           ['event_kind', 'text', False, None],
                                           ['event_us', 'bigint', False, None],
                                           ['event_end_us', 'bigint', False, None],
                                           ['event_precision', 'text', False, None],
                                           ['event_original', 'text', False, None],
                                           ['predecessor_version_id', 'text', False, None],
                                           ['core_from_us', 'bigint', False, None],
                                           ['core_to_us', 'bigint', False, None],
                                           ['attrs', 'jsonb', True, "'{}'::jsonb"]],
                               'constraints': [['version_states_basis_kind_check',
                                                "CHECK ((basis_kind = ANY (ARRAY['article_explicit'::text, "
                                                "'law_default_checked'::text, "
                                                "'law_default_unchecked'::text])))"],
                                               ['version_states_check',
                                                'CHECK (((recorded_to_seq IS NULL) OR (recorded_to_seq > '
                                                'recorded_from_seq)))'],
                                               ['version_states_check1',
                                                'CHECK (((never_effective = 0) OR ((valid_from_kind IS NULL) '
                                                'AND (valid_to_kind IS NULL) AND (end_kind IS NOT NULL) AND '
                                                "(end_kind = 'never_effective'::text) AND (core_from_us IS "
                                                'NULL))))'],
                                               ['version_states_check10',
                                                'CHECK (((valid_to_kind IS NULL) OR (valid_to_kind <> '
                                                "'value'::text) OR ((valid_to_us IS NOT NULL) AND "
                                                '(valid_to_hi_us IS NULL))))'],
                                               ['version_states_check11',
                                                'CHECK (((valid_to_kind IS NULL) OR (valid_to_kind <> '
                                                "'uncertain'::text) OR ((valid_to_us IS NOT NULL) AND "
                                                '(valid_to_hi_us IS NOT NULL) AND (valid_to_hi_us > '
                                                'valid_to_us))))'],
                                               ['version_states_check12',
                                                'CHECK (((valid_to_kind IS NULL) OR (valid_to_kind <> ALL '
                                                "(ARRAY['unknown'::text, 'unbounded'::text])) OR "
                                                '((valid_to_us IS NULL) AND (valid_to_hi_us IS NULL))))'],
                                               ['version_states_check13',
                                                'CHECK (((event_kind IS NOT NULL) OR ((event_us IS NULL) AND '
                                                '(event_end_us IS NULL))))'],
                                               ['version_states_check14',
                                                'CHECK (((event_kind IS NULL) OR (event_kind <> '
                                                "'value'::text) OR ((event_us IS NOT NULL) AND (event_end_us "
                                                'IS NOT NULL) AND (event_end_us > event_us))))'],
                                               ['version_states_check15',
                                                'CHECK (((event_kind IS NULL) OR (event_kind <> '
                                                "'unknown'::text) OR ((event_us IS NULL) AND (event_end_us "
                                                'IS NULL))))'],
                                               ['version_states_check16',
                                                'CHECK (((valid_from_kind IS NULL) OR (valid_to_kind IS '
                                                "NULL) OR (valid_from_kind <> 'value'::text) OR "
                                                "(valid_to_kind <> 'value'::text) OR (valid_from_us < "
                                                'valid_to_us)))'],
                                               ['version_states_check2',
                                                'CHECK (((end_kind IS NULL) OR (end_kind <> '
                                                "'never_effective'::text) OR (never_effective = 1)))"],
                                               ['version_states_check3',
                                                'CHECK (((core_from_us IS NULL) = (core_to_us IS NULL)))'],
                                               ['version_states_check4',
                                                'CHECK (((core_from_us IS NULL) OR (core_from_us < '
                                                'core_to_us)))'],
                                               ['version_states_check5',
                                                'CHECK (((valid_from_kind IS NOT NULL) OR ((valid_from_us IS '
                                                'NULL) AND (valid_from_hi_us IS NULL))))'],
                                               ['version_states_check6',
                                                'CHECK (((valid_from_kind IS NULL) OR (valid_from_kind <> '
                                                "'value'::text) OR ((valid_from_us IS NOT NULL) AND "
                                                '(valid_from_hi_us IS NULL))))'],
                                               ['version_states_check7',
                                                'CHECK (((valid_from_kind IS NULL) OR (valid_from_kind <> '
                                                "'uncertain'::text) OR ((valid_from_us IS NOT NULL) AND "
                                                '(valid_from_hi_us IS NOT NULL) AND (valid_from_hi_us > '
                                                'valid_from_us))))'],
                                               ['version_states_check8',
                                                'CHECK (((valid_from_kind IS NULL) OR (valid_from_kind <> '
                                                "ALL (ARRAY['unknown'::text, 'unbounded'::text])) OR "
                                                '((valid_from_us IS NULL) AND (valid_from_hi_us IS NULL))))'],
                                               ['version_states_check9',
                                                'CHECK (((valid_to_kind IS NOT NULL) OR ((valid_to_us IS '
                                                'NULL) AND (valid_to_hi_us IS NULL))))'],
                                               ['version_states_content_id_version_id_fkey',
                                                'FOREIGN KEY (content_id, version_id) REFERENCES '
                                                'content_revisions(content_id, version_id)'],
                                               ['version_states_end_kind_check',
                                                "CHECK ((end_kind = ANY (ARRAY['repealed'::text, "
                                                "'expired'::text, 'invalidated'::text, "
                                                "'never_effective'::text])))"],
                                               ['version_states_event_kind_check',
                                                "CHECK ((event_kind = ANY (ARRAY['value'::text, "
                                                "'unknown'::text])))"],
                                               ['version_states_never_effective_check',
                                                'CHECK ((never_effective = ANY (ARRAY[(0)::bigint, '
                                                '(1)::bigint])))'],
                                               ['version_states_pkey',
                                                'PRIMARY KEY (version_id, recorded_from_seq)'],
                                               ['version_states_predecessor_version_id_fkey',
                                                'FOREIGN KEY (predecessor_version_id) REFERENCES '
                                                'versions(version_id)'],
                                               ['version_states_recorded_from_seq_fkey',
                                                'FOREIGN KEY (recorded_from_seq) REFERENCES record_tx(seq) '
                                                'DEFERRABLE INITIALLY DEFERRED'],
                                               ['version_states_recorded_to_seq_fkey',
                                                'FOREIGN KEY (recorded_to_seq) REFERENCES record_tx(seq) '
                                                'DEFERRABLE INITIALLY DEFERRED'],
                                               ['version_states_valid_from_kind_check',
                                                "CHECK ((valid_from_kind = ANY (ARRAY['value'::text, "
                                                "'uncertain'::text, 'unknown'::text, 'unbounded'::text])))"],
                                               ['version_states_valid_to_kind_check',
                                                "CHECK ((valid_to_kind = ANY (ARRAY['value'::text, "
                                                "'uncertain'::text, 'unknown'::text, 'unbounded'::text])))"],
                                               ['version_states_version_id_fkey',
                                                'FOREIGN KEY (version_id) REFERENCES versions(version_id)']]},
            'versions': {'columns': [['version_id', 'text', True, None],
                                     ['logical_id', 'text', True, None],
                                     ['pack_id', 'text', True, None],
                                     ['jurisdiction', 'text', True, None],
                                     ['source_key', 'text', True, None],
                                     ['parallel_key', 'text', True, None],
                                     ['version_key', 'text', True, None],
                                     ['first_recorded_seq', 'bigint', True, None]],
                         'constraints': [['versions_first_recorded_seq_fkey',
                                          'FOREIGN KEY (first_recorded_seq) REFERENCES record_tx(seq) '
                                          'DEFERRABLE INITIALLY DEFERRED'],
                                         ['versions_logical_id_jurisdiction_fkey',
                                          'FOREIGN KEY (logical_id, jurisdiction) REFERENCES '
                                          'result_units(logical_id, jurisdiction)'],
                                         ['versions_logical_id_jurisdiction_source_key_parallel_key_ve_key',
                                          'UNIQUE (logical_id, jurisdiction, source_key, parallel_key, '
                                          'version_key)'],
                                         ['versions_logical_id_pack_id_fkey',
                                          'FOREIGN KEY (logical_id, pack_id) REFERENCES '
                                          'logical_targets(logical_id, pack_id) ON UPDATE CASCADE'],
                                         ['versions_pkey', 'PRIMARY KEY (version_id)']]}}}
