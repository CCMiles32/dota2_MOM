-- Exploratory verification queries across Midway of Madness Parquet batches.
-- Run with:
--   duckdb -init output/views.sql < pipeline/explore.sql

.mode box

SELECT '=== 1. TABLE ROW COUNTS ===' AS section;
SELECT 'matches' AS tbl, count(*) AS rows FROM matches
UNION ALL SELECT 'players', count(*) FROM players
UNION ALL SELECT 'rounds', count(*) FROM rounds
UNION ALL SELECT 'player_round_states', count(*) FROM player_round_states
UNION ALL SELECT 'shop_offers', count(*) FROM shop_offers
UNION ALL SELECT 'purchases', count(*) FROM purchases
UNION ALL SELECT 'event_npc_offers', count(*) FROM event_npc_offers
UNION ALL SELECT 'hero_positions', count(*) FROM hero_positions
UNION ALL SELECT 'combat_events', count(*) FROM combat_events
UNION ALL SELECT 'round_damage_profiles (L2)', count(*) FROM round_damage_profiles;

SELECT '=== 2. MATCH METADATA (PATCH BUILD, TIMESTAMP, OUTCOME) ===' AS section;
SELECT
    match_id,
    difficulty,
    radiant_win,
    max_round,
    final_room,
    build_num,
    to_timestamp(end_time) AS match_end_utc,
    duration_sec
FROM matches
ORDER BY match_id;

SELECT '=== 3. EVENT NPC OFFERS & PICKS (SOUVENIR DRAFT + FUNHOUSE NPCS) ===' AS section;
SELECT
    npc_type,
    count(*) AS option_rows,
    sum(CASE WHEN picked THEN 1 ELSE 0 END) AS times_picked,
    sum(CASE WHEN is_optional_objective_reward THEN 1 ELSE 0 END) AS opt_obj_reward_rows
FROM event_npc_offers
GROUP BY npc_type
ORDER BY option_rows DESC;

SELECT '=== 4. R0 DOORPRIZE STARTING SOUVENIR OFFERS vs PICKS (SAMPLE) ===' AS section;
SELECT
    replace(option_desc, '#DOTA_Tooltip_Ability_item_dark_carnival_relic_', '') AS souvenir,
    count(*) AS offered,
    sum(CASE WHEN picked THEN 1 ELSE 0 END) AS picked,
    round(100.0 * avg(CASE WHEN picked THEN 1.0 ELSE 0.0 END), 1) AS pick_pct
FROM event_npc_offers
WHERE npc_type = 'DoorPrize' AND NOT is_dismiss
GROUP BY souvenir
ORDER BY offered DESC, picked DESC
LIMIT 15;

SELECT '=== 5. COG-BOARD UPGRADES & PLAYER PROGRESSION PROXIES ===' AS section;
SELECT
    slot,
    hero_name,
    event_level,
    hero_badge_xp,
    max_shop_columns,
    max_free_rerolls_seen,
    cog_upgrade_count
FROM players
ORDER BY match_id, slot
LIMIT 12;

SELECT '=== 6. TEAM SPREAD (AVERAGE PAIRWISE HERO DISTANCE) BY ROOM & PHASE ===' AS section;
WITH pairs AS (
    SELECT
        a.match_id,
        a.round_number,
        a.room_name,
        a.game_state,
        a.tick,
        sqrt(pow(a.x - b.x, 2) + pow(a.y - b.y, 2)) AS dist
    FROM hero_positions a
    JOIN hero_positions b
      ON a.match_id = b.match_id
     AND a.round_number = b.round_number
     AND a.tick = b.tick
     AND a.slot >= 0 AND b.slot > a.slot
     AND a.alive AND b.alive
)
SELECT
    room_name,
    CASE game_state WHEN 2 THEN 'active_combat' WHEN 4 THEN 'roshan_chase' END AS phase,
    count(*) AS pair_samples,
    round(avg(dist), 0) AS avg_spread_units,
    quantile_cont(dist, 0.90)::INT AS p90_spread
FROM pairs
GROUP BY room_name, game_state
ORDER BY avg_spread_units DESC
LIMIT 12;

SELECT '=== 7. LAYER-2 ROUND DAMAGE PROFILES (PHYSICAL / MAGICAL / PURE + HIT BUCKETS) ===' AS section;
SELECT
    room_name,
    sum(total_dmg) AS total_dmg_taken,
    round(100.0 * sum(CASE WHEN damage_type = 'physical' THEN total_dmg ELSE 0 END) / nullif(sum(total_dmg), 0), 1) AS phys_pct,
    round(100.0 * sum(CASE WHEN damage_type = 'magical'  THEN total_dmg ELSE 0 END) / nullif(sum(total_dmg), 0), 1) AS magic_pct,
    round(100.0 * sum(CASE WHEN damage_type = 'pure'     THEN total_dmg ELSE 0 END) / nullif(sum(total_dmg), 0), 1) AS pure_pct,
    sum(hits_lt50) AS small_lt50,
    sum(hits_50_250) AS med_50_250,
    sum(hits_250_750) AS big_250_750,
    sum(hits_ge750) AS nuke_ge750,
    max(max_hit) AS max_hit
FROM round_damage_profiles
WHERE target_is_hero = true AND attacker_is_hero = false AND round_number >= 1
GROUP BY room_name
ORDER BY total_dmg_taken DESC
LIMIT 12;

SELECT '=== 8. HERO COMBAT STATS ENTERING COGLIACCI (ROUND 14) ===' AS section;
SELECT
    p.match_id,
    m.radiant_win,
    p.hero_name,
    p.max_hp_start,
    p.armor_start,
    p.magic_resist_start,
    p.dmg_max_start,
    p.offer_nw_end
FROM player_round_states p
JOIN matches m USING (match_id)
WHERE p.round_number = 14
ORDER BY m.radiant_win DESC, p.match_id, p.slot
LIMIT 12;

SELECT '=== 9. SHOP OFFERS SUMMARY (INCLUDING RECIPE & CARD REPLACEMENT BUYS) ===' AS section;
SELECT
    offer_kind,
    count(*) AS offered,
    sum(CASE WHEN bought THEN 1 ELSE 0 END) AS bought_cnt,
    round(100.0 * avg(CASE WHEN bought THEN 1.0 ELSE 0.0 END), 1) AS buy_pct,
    round(100.0 * avg(CASE WHEN locked THEN 1.0 ELSE 0.0 END), 1) AS pinned_pct
FROM shop_offers
GROUP BY offer_kind
ORDER BY offered DESC;

SELECT '=== 10. COMBAT EVENT TYPES & SELECTIVE MODIFIERS ===' AS section;
SELECT
    event_type,
    count(*) AS rows
FROM combat_events
GROUP BY event_type
ORDER BY rows DESC;
