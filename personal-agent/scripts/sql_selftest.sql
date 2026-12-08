-- ===== 资料库：建表后的功能验证（在临时库里跑，跑完删库） =====
\echo '--- 1. 插入文档（模拟 library.insert_doc） ---'
insert into docs (id, seq, path, title, tier, category, title_zh, title_en, lang,
                  summary, tags, sha256, size_bytes, original_name, title_key,
                  status, analysis, pages, updated_at)
values ('testdoc00001', nextval('docs_seq'), '/data/library/standard/0001-x.pdf', '测试标准', 'internal',
        'standard', '测试标准', null, 'zh', '摘要', array['标准'], 'abc123', 100, 'x.pdf', '测试标准',
        'processing', '{"key_points":["a"],"doc_number":"GB/T 99999-2026"}'::jsonb, null, now());

\echo '--- 2. 收尾更新 ---'
update docs set status = 'ready', pages = 3, updated_at = now() where id = 'testdoc00001';

\echo '--- 3. 列表查询（带筛选 + 分页） ---'
select d.id, d.seq, d.category, d.title, d.title_zh, d.title_en, d.lang,
       d.pages, d.summary, d.status, d.pair_id, d.tags, d.created_at,
       d.original_name, d.size_bytes,
       (select count(*) from chunks c where c.doc_id = d.id) as chunks
  from docs d
 where true
   and (coalesce(d.title_zh, '') ilike '%测%' or coalesce(d.title_en, '') ilike '%测%')
   and d.category = 'standard'
   and '标准' = any(d.tags)
 order by d.seq desc nulls last
 limit 10;

\echo '--- 4. 标签聚合 ---'
select tag, count(*) as n
  from (select unnest(tags) as tag from docs) s
 where tag <> ''
 group by tag
 order by n desc, tag
 limit 100;

\echo '--- 5. 中译稿配对候选 ---'
select id, lang, title_key, original_name, title_en, title_zh, analysis
  from docs
 where id <> 'testdoc00001'
   and coalesce(lang, '') <> 'zh'
   and coalesce(lang, '') in ('zh', 'en')
   and pair_id is null
 order by seq desc
 limit 400;

\echo '--- 6. 写配对 ---'
update docs set pair_id = 'other000001', updated_at = now() where id = 'testdoc00001';

\echo '--- 7. 分块写入（向量字面量） ---'
insert into chunks (doc_id, ord, page, heading, content, embedding)
values ('testdoc00001', 0, 1, null, '这是一段测试内容',
        (array_fill(0.1::real, ARRAY[1024]))::vector);

\echo '--- 8. 单文档向量检索（和上一句同形） ---'
select id, doc_id, page, heading, content,
       1 - (embedding <=> (array_fill(0.1::real, ARRAY[1024]))::vector) as vec_score
  from chunks
 where doc_id = 'testdoc00001'
 order by embedding <=> (array_fill(0.1::real, ARRAY[1024]))::vector
 limit 12;

\echo '--- 9. 任务进度 ---'
insert into jobs (kind, payload) values ('ingest_batch', '{"batch_id":"t1"}'::jsonb) returning id;
update jobs set progress = '{"total":2,"done":1}'::jsonb where id = (select max(id) from jobs);
select id, kind, status, progress from jobs order by id desc limit 1;

\echo '--- 10. 文档对话 ---'
insert into doc_threads (doc_id, title) values ('testdoc00001', '测试对话') returning id;
insert into doc_messages (thread_id, role, content) values (1, 'user', '这是什么');
insert into doc_messages (thread_id, role, content, citations)
values (1, 'assistant', '这是测试', '[{"n":1,"page":1}]'::jsonb);

select t.id, t.title, t.created_at, t.updated_at, count(m.id) as messages
  from doc_threads t
  left join doc_messages m on m.thread_id = t.id
 where t.doc_id = 'testdoc00001'
 group by t.id
 order by t.updated_at desc, t.id desc
 limit 100;

\echo '--- 11. 编辑元数据（PATCH 的 coalesce 写法） ---'
update docs
   set title_zh = coalesce('改过的标题', title_zh),
       title_en = coalesce(null, title_en),
       category = coalesce('paper', category),
       summary  = coalesce(null, summary),
       tags     = coalesce(array['新标签'], tags),
       updated_at = now()
 where id = 'testdoc00001'
returning id, seq, category, title_zh, title_en, tags, summary;

\echo '--- 12. 失败标记（jsonb 拼接） ---'
update docs set status = 'failed', analysis = analysis || '{"error":"boom"}'::jsonb
 where id = 'testdoc00001';

\echo '--- 13. 删除对话级联 ---'
delete from doc_threads where id = 1;
select count(*) as left_messages from doc_messages;

\echo '--- 14. 老数据兼容：documents 聚合查询 ---'
select d.id, d.title, d.path, d.pages, d.tier, count(c.id) as chunks
  from docs d
  left join chunks c on c.doc_id = d.id
 group by d.id, d.title, d.path, d.pages, d.tier
 order by d.created_at desc;

\echo '=== 全部通过 ==='
