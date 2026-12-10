SELECT DISTINCT ON (cs.session)
    cs.session         AS session_id,
    cs.session_status,
    cs.session_type,
    st.location        AS user_location,
    st.language
FROM chatbot_chatsession cs
LEFT JOIN LATERAL (
    SELECT s.location, s.language
    FROM chatbot_story s
    WHERE s.session = cs.session
    ORDER BY s.created_at ASC, s.id ASC
    LIMIT 1
) st ON TRUE
WHERE cs.session = ANY(%(session_ids)s::text[])
ORDER BY cs.session,
         COALESCE(cs.session_type = ANY(%(discussion_types)s::text[]), FALSE) DESC,
         cs.created_at ASC, cs.id ASC
