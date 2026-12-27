import com.github.luben.zstd.ZstdInputStream;
import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.reflect.TypeToken;
import org.apache.commons.compress.compressors.bzip2.BZip2CompressorInputStream;
import skadistats.clarity.model.CombatLogEntry;
import skadistats.clarity.model.Entity;
import skadistats.clarity.model.FieldPath;
import skadistats.clarity.model.StringTable;
import skadistats.clarity.model.Vector;
import skadistats.clarity.processor.entities.Entities;
import skadistats.clarity.processor.entities.OnEntityCreated;
import skadistats.clarity.processor.entities.OnEntityDeleted;
import skadistats.clarity.processor.entities.OnEntityUpdated;
import skadistats.clarity.processor.entities.UsesEntities;
import skadistats.clarity.processor.gameevents.OnCombatLogEntry;
import skadistats.clarity.processor.reader.OnMessage;
import skadistats.clarity.processor.reader.OnTickStart;
import skadistats.clarity.processor.runner.Context;
import skadistats.clarity.processor.runner.SimpleRunner;
import skadistats.clarity.processor.stringtables.StringTables;
import skadistats.clarity.processor.stringtables.UsesStringTable;
import skadistats.clarity.source.InputStreamSource;
import skadistats.clarity.source.MappedFileSource;
import skadistats.clarity.source.Source;
import skadistats.clarity.wire.dota.common.proto.DOTAModifiers;
import skadistats.clarity.wire.shared.demo.proto.Demo;

import java.io.BufferedInputStream;
import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.zip.GZIPInputStream;

/**
 * Layer-1 Fact Extractor (v2) for Dota 2 Midway of Madness (DarkCarnival / game_mode = 19).
 *
 * Supports:
 *   - Multi-threaded batch parsing inside a single JVM (--threads N)
 *   - Streaming in-memory decompression of .dem.bz2 (Zstd, BZip2, Gzip) or zero-copy mmap for raw .dem
 *   - 9 normalized NDJSON fact tables ready for batched DuckDB -> Parquet export:
 *       1. matches.ndjson             (outcome, difficulty, seed, patch build, server, end_time)
 *       2. players.ndjson             (hero, facet, event XP/lvl, guild, full Cog-board upgrades, souvenirs)
 *       3. rounds.ndjson              (timing, stars, elites, enemies, opt objectives, rollover, room bounds)
 *       4. player_round_states.ndjson (gold/NW, rerolls, roll-by-roll item pool, combat stats, abilities/talents, inventory+augments)
 *       5. shop_offers.ndjson         (all offered cards/components/LTOs/scrolls/recipes + replacement-buy detection)
 *       6. purchases.ndjson           (combat-log purchase events)
 *       7. event_npc_offers.ndjson    (DoorPrize 3-Souvenir draft, SouvenirDealer, Tonko, Splashy, LifeBroker, etc.)
 *       8. hero_positions.ndjson      (3-second combat snapshots for heroes + bosses/Roshan)
 *       9. combat_events.ndjson       (damage/heal/death/gold/ability/item/crit + selective hero/boss CC & debuffs)
 */
@UsesEntities
@UsesStringTable("*")
public class MomParser implements AutoCloseable {

    private static final int NUM_PLAYERS = 4;
    private static final int CARD_LOCK_MASK_BITS = 0x0F; // bits 0..3 = shop card columns (excludes bit 30 UI flag)
    private static final double TICKS_PER_SEC = 30.0;
    private static final long STEAM64_OFFSET = 76561197960265728L;
    private static final int NULL_HANDLE = 16777215;
    private static final int POSITION_SAMPLE_INTERVAL_TICKS = 90; // every 3.0s during combat
    private static final int CHUNK_FLUSH_SIZE = 2000;
    private static final double SOURCE2_CELL_SIZE = 128.0;
    private static final double SOURCE2_ORIGIN_OFFSET = 16384.0;

    // --- Normalized Row POJOs ---

    static class MatchRow {
        long match_id;
        String replay_file;
        Integer difficulty;
        Integer random_seed;
        int winner_team;       // 2 = Radiant (Win), 3 = Dire (Loss)
        boolean radiant_win;
        int max_round;
        String final_room;
        boolean cogliacci_killed;
        int total_ticks;
        double duration_sec;
        Double playback_time_sec;
        Integer build_num;
        String game_dir;
        String server_name;
        Long end_time;
        double parse_time_sec;
    }

    static class PlayerRow {
        long match_id;
        int slot;
        String name;
        Long steam_id;
        Long account_id;
        Integer hero_id;
        String hero_name;
        Long hero_facet_key;
        Integer selected_hero_facet;
        Integer final_level;
        // Player progression / party proxies from replay
        Integer event_level;
        Integer event_points;
        Integer hero_badge_xp;
        Long guild_id;
        Boolean is_party_guild;
        // Cog-board meta-progression (scalar proxies + full modifier list)
        Integer respawns_r0_start;
        Integer respawns_r1_start;
        int max_shop_columns;
        int max_free_rerolls_seen;
        float life_cost_reduction_pct;
        int max_respawns_bonus;
        int cog_upgrade_count;
        String cog_upgrades_json;
        String final_souvenirs_json;
    }

    static class RoundRow {
        long match_id;
        int round_number;
        int encounter_id;
        String room_name;
        int act;
        boolean is_boss_round;
        boolean is_minigame_round;
        // Pre-round offer phase
        String offer_source_phase;
        Integer offer_start_tick;
        Integer offer_end_tick;
        Double offer_duration_sec;
        // Combat phase (STATE=0 intro, STATE=2 active combat, STATE=4 Roshan chase)
        int combat_start_tick;
        Integer active_combat_tick;
        Integer roshan_chase_tick;
        int combat_end_tick;
        double combat_duration_sec;
        double roshan_chase_duration_sec;
        Integer phase_time_left_end;
        // Round outcomes & objectives
        Integer stars_earned;
        Integer max_stars;
        int num_enemies;
        int enemies_killed;
        int num_breakables;
        int round_score;
        int round_max_score;
        int gold_rewarded;
        int xp_rewarded;
        int combat_gold_rolled_over_in;
        int combat_gold_rollover;
        int combat_xp_rolled_over_in;
        int combat_xp_rollover;
        int elites_spawned;
        int elites_defeated;
        String optional_objective_type;
        Integer optional_objective_final_state;
        String minigame_stats_json;
        // Stage bounding box for normalizing spatial coordinates
        Double minimap_center_x;
        Double minimap_center_y;
        Double minimap_room_w;
        Double minimap_room_h;
    }

    static class PlayerRoundStateRow {
        long match_id;
        int round_number;
        int slot;
        String hero_name;
        // Offer phase state
        Integer offer_gold_start;
        Integer offer_gold_end;
        Integer offer_nw_start;
        Integer offer_nw_end;
        Integer tickets_start;
        Integer tickets_end;
        int rerolls_in_offer;
        Integer free_rerolls_start;
        Integer reroll_cost_start;
        Integer free_rerolls_end;
        Integer reroll_cost_end;
        Integer rerolls_purchased;
        Integer lives_purchased;
        Integer tomes_purchased;
        boolean pinned_any_in_offer;
        Integer locked_mask_start;
        int locked_mask_end;
        int card_lock_mask_end;
        boolean tome_bought;
        boolean life_bought;
        boolean shard_purchased;
        boolean scepter_purchased;
        Integer gold_debt;
        Integer selected_souvenir;
        String event_npcs_json;
        String souvenirs_acquired_json;
        String inventory_after_offer_json;
        String abilities_after_offer_json;
        int item_pool_size_start;
        int item_pool_size_end;
        String item_pool_ids_start_json;
        String item_pool_per_roll_json;
        // Hero combat stats entering round
        Integer max_hp_start;
        Double armor_start;
        Double magic_resist_start;
        Double str_start;
        Double agi_start;
        Double int_start;
        Integer dmg_min_start;
        Integer dmg_max_start;
        Integer dmg_bonus_start;
        Double hp_regen_start;
        // Combat phase end state
        Integer level_end;
        Integer combat_gold_start;
        Integer combat_gold_end;
        Integer combat_nw_start;
        Integer combat_nw_end;
        Integer respawns_end;
        Integer auto_revive_gold_charged;
        Boolean owes_life_for_revive;
    }

    static class ShopOfferRow {
        long match_id;
        int round_number;      // upcoming round this shop prepares for (2..14)
        int slot;
        int roll_number;
        int tick;
        String offer_kind;     // shop_item_header, shop_item_component, limited_time_offer, enchantment_scroll, recipe
        int card_slot;
        int component_index;   // -1 for header/LTO/scroll/recipe
        int parent_item_id;
        String parent_item_name;
        int recipe_id;
        int item_id;
        String item_name;
        int affix_id;
        int affix_level;
        int eldritch_affix_id;
        int rarity_id;
        float price_discount;
        boolean is_souvenir;
        boolean bought;
        boolean locked;
    }

    static class PurchaseRow {
        long match_id;
        int round_number;
        int game_state;
        int tick;
        int slot;
        String hero_name;
        String item_name;
    }

    static class EventNpcOfferRow {
        long match_id;
        int round_number;      // upcoming round if offered in Starting Room / Airlock
        int slot;
        String hero_name;
        int npc_handle;
        String npc_type;
        boolean is_optional_objective_reward;
        int spawn_tick;
        int option_index;
        String option_name;
        String option_desc;
        int ability_id;        // zigzag decoded
        int ability_id_2;      // zigzag decoded
        int ability_level;
        int gold_cost;
        int gold_reward;
        int ticket_cost;
        int eldritch_modifier_id;
        int arcana_card_id;
        boolean is_dismiss;
        int initial_stock;
        int final_stock;
        boolean interacted;
        boolean picked;
    }

    static class HeroPositionRow {
        long match_id;
        int round_number;
        int encounter_id;
        String room_name;
        int game_state;
        int tick;
        double time_in_round_sec;
        int slot;              // 0..3 for heroes, -1 for boss / Cosmic Roshan
        String unit_name;
        double x;
        double y;
        Integer hp;
        Integer max_hp;
        Integer mana;
        boolean alive;
    }

    static class CombatEventRow {
        long match_id;
        int round_number;
        int encounter_id;
        String room_name;
        int game_state;        // 0=intro, 2=active_combat, 4=roshan_chase, 6=airlock
        int tick;
        double time_in_round_sec;
        String event_type;     // damage, heal, death, gold, ability, item, crit, modifier_add, modifier_remove
        String attacker;
        boolean attacker_is_hero;
        boolean attacker_is_illusion;
        String target;
        boolean target_is_hero;
        boolean target_is_illusion;
        String inflictor;
        String damage_type;    // physical, magical, pure, untyped
        String damage_category;// spell, attack, none
        int value;
        Integer gold_reason;
        Integer target_hp_after;
        Double modifier_duration;
        boolean is_lifesteal;
        boolean is_spell_attack;
    }

    // --- Helper POJOs for JSON-serialized nested snapshots ---

    static class CogUpgrade {
        int id;
        double val;
        double mult;
    }

    static class SouvenirInfo {
        String entity_class;
        int handle;
        int eldritch_modifier_id;
    }

    static class SocketedAugment {
        String augment_name;
        int level;
        int imbued_ability;
    }

    static class EquippedItem {
        int inv_slot;
        String entity_class;
        String item_name;
        Integer purchased_price;
        Boolean upgraded_with_tome;
        Integer charges;
        Integer upgrade_progress;
        Integer upgrade_goal;
        List<SocketedAugment> augments = new ArrayList<>();
    }

    static class AbilityState {
        String name;
        int level;
    }

    static class RollPoolSnapshot {
        int roll;
        List<Integer> pool_ids;
    }

    // --- Internal Tracking Classes ---

    static class PendingOffer {
        String sourcePhase;
        int startTick;
        int endTick;
        int[] startRollCount = new int[NUM_PLAYERS];
        int[] startCardLockMask = new int[NUM_PLAYERS];
        int[] prevCardLockMask = new int[NUM_PLAYERS];
        int[] activeCols = new int[]{4, 4, 4, 4};
        Integer[] prevGold = new Integer[NUM_PLAYERS];
        PlayerRoundStateRow[] playerRows = new PlayerRoundStateRow[NUM_PLAYERS];
        @SuppressWarnings("unchecked")
        Set<String>[] npcsPerPlayer = new LinkedHashSet[NUM_PLAYERS];
        @SuppressWarnings("unchecked")
        List<SouvenirInfo>[] newSouvenirs = new ArrayList[NUM_PLAYERS];
        @SuppressWarnings("unchecked")
        List<ShopOfferRow>[] offerRows = new ArrayList[NUM_PLAYERS];
        @SuppressWarnings("unchecked")
        List<ShopOfferRow>[] activeRollRows = new ArrayList[NUM_PLAYERS];
        @SuppressWarnings("unchecked")
        List<RollPoolSnapshot>[] rollPools = new ArrayList[NUM_PLAYERS];
        int[][] activeCardIds = new int[NUM_PLAYERS][8];
        int[][] activeLtoIds = new int[NUM_PLAYERS][8];
        int[][] activeScrollIds = new int[NUM_PLAYERS][8];
        int[][] activeRecipeIds = new int[NUM_PLAYERS][8];
    }

    static class NpcTracker {
        int handle;
        String npcType;
        int roundNumber;
        int spawnTick;
        boolean optionalObjectiveReward;
        // slot -> (optionIndex -> row)
        @SuppressWarnings("unchecked")
        Map<Integer, EventNpcOfferRow>[] optionsBySlot = new TreeMap[NUM_PLAYERS];

        NpcTracker(int handle, String npcType, int roundNumber, int spawnTick) {
            this.handle = handle;
            this.npcType = npcType;
            this.roundNumber = roundNumber;
            this.spawnTick = spawnTick;
            for (int p = 0; p < NUM_PLAYERS; p++) {
                optionsBySlot[p] = new TreeMap<>();
            }
        }
    }

    // --- Thread-Safe Chunked Streaming Writers ---

    static class TableWriters implements AutoCloseable {
        final Path tempDir;
        final AtomicLong tempSeq = new AtomicLong(0);
        final BufferedWriter matches;
        final BufferedWriter players;
        final BufferedWriter rounds;
        final BufferedWriter playerRoundStates;
        final BufferedWriter shopOffers;
        final BufferedWriter purchases;
        final BufferedWriter eventNpcOffers;
        final BufferedWriter heroPositions;
        final BufferedWriter combatEvents;

        TableWriters(Path outDir) throws IOException {
            Files.createDirectories(outDir);
            tempDir = outDir.resolve(".tmp_matches");
            Files.createDirectories(tempDir);
            matches = Files.newBufferedWriter(outDir.resolve("matches.ndjson"));
            players = Files.newBufferedWriter(outDir.resolve("players.ndjson"));
            rounds = Files.newBufferedWriter(outDir.resolve("rounds.ndjson"));
            playerRoundStates = Files.newBufferedWriter(outDir.resolve("player_round_states.ndjson"));
            shopOffers = Files.newBufferedWriter(outDir.resolve("shop_offers.ndjson"));
            purchases = Files.newBufferedWriter(outDir.resolve("purchases.ndjson"));
            eventNpcOffers = Files.newBufferedWriter(outDir.resolve("event_npc_offers.ndjson"));
            heroPositions = Files.newBufferedWriter(outDir.resolve("hero_positions.ndjson"));
            combatEvents = Files.newBufferedWriter(outDir.resolve("combat_events.ndjson"));
        }

        Path newTempFile(String prefix) {
            return tempDir.resolve(prefix + "_" + tempSeq.incrementAndGet() + ".ndjson");
        }

        void writeLines(BufferedWriter w, List<String> lines) throws IOException {
            if (lines.isEmpty()) return;
            synchronized (w) {
                for (String line : lines) {
                    w.write(line);
                    w.newLine();
                }
            }
        }

        void appendFileAndLines(BufferedWriter dst, Path spilledFile, List<String> tailLines) throws IOException {
            boolean hasFile = spilledFile != null && Files.exists(spilledFile);
            if (!hasFile && tailLines.isEmpty()) return;
            synchronized (dst) {
                if (hasFile) {
                    char[] buf = new char[65536];
                    try (BufferedReader r = Files.newBufferedReader(spilledFile)) {
                        int n;
                        while ((n = r.read(buf)) >= 0) {
                            if (n > 0) dst.write(buf, 0, n);
                        }
                    }
                }
                for (String line : tailLines) {
                    dst.write(line);
                    dst.newLine();
                }
            }
        }

        @Override
        public void close() throws IOException {
            try {
                matches.close();
                players.close();
                rounds.close();
                playerRoundStates.close();
                shopOffers.close();
                purchases.close();
                eventNpcOffers.close();
                heroPositions.close();
                combatEvents.close();
            } finally {
                if (Files.exists(tempDir)) {
                    try (var s = Files.list(tempDir)) {
                        for (Path p : s.toList()) {
                            Files.deleteIfExists(p);
                        }
                    } catch (IOException ignored) {
                    }
                    Files.deleteIfExists(tempDir);
                }
            }
        }
    }

    // --- Replay Stream Opener (raw .dem mmap OR in-memory Zstd/BZip2/Gzip streaming) ---

    static class ReplaySourceHandle implements AutoCloseable {
        final Source source;
        final InputStream underlyingStream;
        final String codec;

        ReplaySourceHandle(Source source, InputStream underlyingStream, String codec) {
            this.source = source;
            this.underlyingStream = underlyingStream;
            this.codec = codec;
        }

        @Override
        public void close() throws IOException {
            try {
                source.close();
            } finally {
                if (underlyingStream != null) {
                    underlyingStream.close();
                }
            }
        }
    }

    private static ReplaySourceHandle openReplaySource(Path path) throws IOException {
        byte[] magic = new byte[8];
        int read;
        try (InputStream in = Files.newInputStream(path)) {
            read = in.read(magic);
        }
        if (read < 4) {
            throw new IOException("Replay file too small: " + path);
        }

        // Raw Source 2 .dem ("PBDEMS2") -> zero-copy mmap
        if (read >= 7
                && magic[0] == 'P' && magic[1] == 'B' && magic[2] == 'D'
                && magic[3] == 'E' && magic[4] == 'M' && magic[5] == 'S' && magic[6] == '2') {
            return new ReplaySourceHandle(new MappedFileSource(path.toString()), null, "raw");
        }

        InputStream fileBuf = new BufferedInputStream(Files.newInputStream(path), 1 << 20);
        try {
            // Zstandard magic: 28 B5 2F FD
            if ((magic[0] & 0xFF) == 0x28 && (magic[1] & 0xFF) == 0xB5
                    && (magic[2] & 0xFF) == 0x2F && (magic[3] & 0xFF) == 0xFD) {
                InputStream zst = new BufferedInputStream(new ZstdInputStream(fileBuf), 1 << 20);
                return new ReplaySourceHandle(new InputStreamSource(zst), zst, "zstd");
            }
            // BZip2 magic: "BZh"
            if (magic[0] == 'B' && magic[1] == 'Z' && magic[2] == 'h') {
                InputStream bz2 = new BufferedInputStream(new BZip2CompressorInputStream(fileBuf, true), 1 << 20);
                return new ReplaySourceHandle(new InputStreamSource(bz2), bz2, "bz2");
            }
            // Gzip magic: 1F 8B
            if ((magic[0] & 0xFF) == 0x1F && (magic[1] & 0xFF) == 0x8B) {
                InputStream gz = new BufferedInputStream(new GZIPInputStream(fileBuf, 1 << 16), 1 << 20);
                return new ReplaySourceHandle(new InputStreamSource(gz), gz, "gzip");
            }
            fileBuf.close();
            throw new IOException(String.format("Unknown replay magic bytes for %s: %02x %02x %02x %02x",
                    path, magic[0], magic[1], magic[2], magic[3]));
        } catch (Throwable t) {
            fileBuf.close();
            if (t instanceof IOException ioe) throw ioe;
            throw new IOException("Failed opening compressed replay " + path, t);
        }
    }

    // --- Per-Match Runtime State ---

    private final long matchId;
    private final String replayFile;
    private final Map<Integer, String> itemNames;
    private final TableWriters writers;
    private final Gson compactGson = new GsonBuilder().create();

    private final MatchRow matchRow = new MatchRow();
    private final PlayerRow[] playerRows = new PlayerRow[NUM_PLAYERS];
    private final Map<Integer, RoundRow> roundsByNum = new TreeMap<>();
    private final Map<Integer, PlayerRoundStateRow[]> prsByRound = new TreeMap<>();
    private final List<PurchaseRow> purchaseRows = new ArrayList<>();
    private final List<ShopOfferRow> allShopOfferRows = new ArrayList<>();
    private final Map<Integer, NpcTracker> trackedNpcs = new LinkedHashMap<>();

    // Per-match isolated high-volume buffers (spilled to per-match temp files until match finishes atomically)
    private final List<String> combatBuffer = new ArrayList<>(CHUNK_FLUSH_SIZE);
    private final List<String> positionBuffer = new ArrayList<>(CHUNK_FLUSH_SIZE);
    private Path combatSpillPath = null;
    private BufferedWriter combatSpillWriter = null;
    private Path positionSpillPath = null;
    private BufferedWriter positionSpillWriter = null;
    private int combatEventsWritten = 0;
    private int positionRowsWritten = 0;

    private final Map<String, Integer> heroNameToSlot = new LinkedHashMap<>();
    private final String[] slotToHeroName = new String[NUM_PLAYERS];
    private final int[] slotToHeroHandle = {-1, -1, -1, -1};
    private final Map<Integer, String> handleToClass = new LinkedHashMap<>();
    private final List<Set<Integer>> seenRelicHandles = new ArrayList<>();
    private final Map<Integer, String> trackedBossHandles = new LinkedHashMap<>();

    private int currentGameRound = 0;
    private int currentGameState = 6;
    private int currentEncounter = 0;
    private String currentRoomName = "";
    private int currentCombatStartTick = 0;
    private int lastTick = 0;
    private int lastPositionSampleTick = -1000;
    private boolean cogUpgradesCaptured = false;
    private final int[] lastSeenRollCount = {-1, -1, -1, -1};

    private PendingOffer pendingOffer = null;
    private Entity gameModeEntity = null;
    private Entity dataRadiantEntity = null;
    private Entity playerResourceEntity = null;
    private Entity affixManagerEntity = null;
    private Entity rollingGlobeEntity = null;
    private Entity playerBattleArenaEntity = null;

    // Active round optional objective + elites tracking
    private final Map<Integer, String> roundOptObjType = new HashMap<>();
    private final Map<Integer, Integer> roundOptObjState = new HashMap<>();
    private final Map<Integer, Integer> roundElitesSpawned = new HashMap<>();
    private final Map<Integer, Integer> roundElitesDefeated = new HashMap<>();

    public MomParser(long matchId, String replayFile, Map<Integer, String> itemNames, TableWriters writers) {
        this.matchId = matchId;
        this.replayFile = replayFile;
        this.itemNames = itemNames;
        this.writers = writers;
        this.matchRow.match_id = matchId;
        this.matchRow.replay_file = replayFile;

        for (int p = 0; p < NUM_PLAYERS; p++) {
            PlayerRow pr = new PlayerRow();
            pr.match_id = matchId;
            pr.slot = p;
            playerRows[p] = pr;
            seenRelicHandles.add(new LinkedHashSet<>());
        }
    }

    // --- Helpers ---

    private static int zz(int raw) {
        return (raw >>> 1) ^ -(raw & 1);
    }

    private static Object sp(Entity e, String prop) {
        return (e != null && e.hasProperty(prop)) ? e.getProperty(prop) : null;
    }

    private static Integer si(Entity e, String prop) {
        Object v = sp(e, prop);
        return v instanceof Number n ? n.intValue() : null;
    }

    private static Long sl(Entity e, String prop) {
        Object v = sp(e, prop);
        return v instanceof Number n ? n.longValue() : null;
    }

    private static Float sf(Entity e, String prop) {
        Object v = sp(e, prop);
        return v instanceof Number n ? n.floatValue() : null;
    }

    private static Boolean sb(Entity e, String prop) {
        Object v = sp(e, prop);
        return v instanceof Boolean b ? b : null;
    }

    private static String ss(Entity e, String prop) {
        Object v = sp(e, prop);
        return v != null ? v.toString() : null;
    }

    private static double[] svec2(Entity e, String prop) {
        Object v = sp(e, prop);
        if (v instanceof Vector vec && vec.getDimension() >= 2) {
            return new double[]{vec.getElement(0), vec.getElement(1)};
        }
        if (v instanceof float[] fa && fa.length >= 2) {
            return new double[]{fa[0], fa[1]};
        }
        return null;
    }

    private static double round1(double v) {
        return Math.round(v * 10.0) / 10.0;
    }

    private static double round2(double v) {
        return Math.round(v * 100.0) / 100.0;
    }

    private static int computeAct(int roundNum) {
        if (roundNum <= 4) return 1;
        if (roundNum <= 9) return 2;
        return 3;
    }

    private static boolean isBossRoom(String room, int roundNum) {
        if (roundNum == 4 || roundNum == 9 || roundNum >= 14) return true;
        return room != null && (room.contains("arena")
                && !room.contains("rolling_globe")
                && !room.contains("player_battle")
                && !room.contains("cosmic"));
    }

    private static boolean isMinigameRoom(String room, int roundNum) {
        if (roundNum == 5 || roundNum == 10) return true;
        return room != null && (room.contains("rolling_globe") || room.contains("player_battle"));
    }

    private static String damageTypeName(int dt) {
        return switch (dt) {
            case 1 -> "physical";
            case 2 -> "magical";
            case 4 -> "pure";
            default -> "untyped";
        };
    }

    private static String damageCatName(CombatLogEntry e) {
        if (!e.hasDamageCategory()) return "none";
        return switch (e.getDamageCategory()) {
            case 0 -> "spell";
            case 1 -> "attack";
            default -> "none";
        };
    }

    private static boolean isTrackedBossClassOrName(String cls, String entName) {
        if (cls.startsWith("CDOTA_Unit_Hero_")) return false;
        String cl = cls.toLowerCase();
        String en = entName != null ? entName.toLowerCase() : "";
        return cl.contains("cogliacci") || cl.contains("roshan") || cl.contains("primalbeast")
                || cl.contains("automaton") || cl.contains("boss")
                || en.contains("cogliacci") || en.contains("roshan") || en.contains("boss")
                || en.contains("automaton") || en.contains("primal_beast");
    }

    private static boolean isInterestingModifier(CombatLogEntry entry, String inflictor) {
        if (inflictor == null) return false;
        String lower = inflictor.toLowerCase();
        // Always capture boss, Roshan, elite ascension, and Cogliacci mechanics
        if (lower.contains("cogliacci") || lower.contains("roshan") || lower.contains("spotlight")
                || lower.contains("wheel") || lower.contains("dark_carnival_ascension")
                || lower.contains("grab_and_throw")) {
            return true;
        }
        // On heroes, capture CC / major debuffs without passive aura spam
        if (entry.hasTargetHero() && entry.isTargetHero()) {
            if ((entry.hasSilenceModifier() && entry.isSilenceModifier())
                    || (entry.hasRootModifier() && entry.isRootModifier())
                    || (entry.hasArmorDebuffModifier() && entry.isArmorDebuffModifier())
                    || (entry.hasNoPhysicalDamageModifier() && entry.isNoPhysicalDamageModifier())
                    || (entry.hasMotionControllerModifier() && entry.isMotionControllerModifier())) {
                return true;
            }
            if (lower.contains("stun") || lower.contains("hex") || lower.contains("fear")
                    || lower.contains("taunt") || lower.contains("disarm") || lower.contains("mute")
                    || lower.contains("break") || lower.contains("sleep") || lower.contains("cyclone")
                    || lower.contains("leash") || lower.contains("frozen") || lower.contains("decrepify")
                    || lower.contains("pulverize") || lower.contains("onslaught") || lower.contains("black_king_bar")) {
                return true;
            }
        }
        return false;
    }

    private String resolveEntityNameFromTable(Context ctx, Entity ent) {
        if (ent == null) return null;
        Integer idx = si(ent, "m_pEntity.m_nameStringTableIndex");
        if (idx == null || idx < 0) return null;
        StringTables sts = ctx.getProcessor(StringTables.class);
        if (sts == null) return null;
        StringTable entityNames = sts.forName("EntityNames");
        if (entityNames == null) return null;
        return entityNames.getNameByIndex(idx);
    }

    private Integer getPlayerGold(int slot) {
        if (dataRadiantEntity == null) return null;
        String pfx = String.format("m_vecDataTeam.%04d.", slot);
        Integer rel = si(dataRadiantEntity, pfx + "m_iReliableGold");
        Integer unrel = si(dataRadiantEntity, pfx + "m_iUnreliableGold");
        if (rel == null && unrel == null) return null;
        return (rel != null ? rel : 0) + (unrel != null ? unrel : 0);
    }

    private Integer getPlayerNetWorth(int slot) {
        if (dataRadiantEntity == null) return null;
        return si(dataRadiantEntity, String.format("m_vecDataTeam.%04d.m_iNetWorth", slot));
    }

    private List<Integer> readItemPool(Entity gm, int slot) {
        List<Integer> pool = new ArrayList<>();
        if (gm == null) return pool;
        String pfx = String.format("m_vecPlayerData.%04d.m_vecItemPool.", slot);
        for (int i = 0; i < 128; i++) {
            Integer raw = si(gm, String.format("%s%04d", pfx, i));
            if (raw == null) break;
            int id = zz(raw);
            if (id > 0) pool.add(id);
        }
        return pool;
    }

    /** Capture all permanent Cog-board upgrades from ActiveModifiers (modifier_dark_carnival_game_mode_modifier). */
    private void captureCogBoardUpgrades(Context ctx) {
        if (cogUpgradesCaptured) return;
        Map<Integer, Integer> handleToSlot = new HashMap<>();
        for (int p = 0; p < NUM_PLAYERS; p++) {
            if (slotToHeroHandle[p] > 0 && slotToHeroHandle[p] != NULL_HANDLE) {
                handleToSlot.put(slotToHeroHandle[p], p);
            }
        }
        if (handleToSlot.isEmpty()) return;

        StringTables sts = ctx.getProcessor(StringTables.class);
        if (sts == null) return;
        StringTable active = sts.forName("ActiveModifiers");
        StringTable names = sts.forName("ModifierNames");
        if (active == null || names == null) return;

        @SuppressWarnings("unchecked")
        Map<Integer, CogUpgrade>[] perPlayer = new TreeMap[NUM_PLAYERS];
        for (int p = 0; p < NUM_PLAYERS; p++) perPlayer[p] = new TreeMap<>();

        int foundTotal = 0;
        for (int i = 0; i < active.getEntryCount(); i++) {
            var val = active.getValueByIndex(i);
            if (val == null || val.size() == 0) continue;
            try {
                var mod = DOTAModifiers.CDOTAModifierBuffTableEntry.parseFrom(val);
                Integer slot = handleToSlot.get(mod.getParent());
                if (slot == null) continue;
                String mname = names.getNameByIndex(mod.getModifierClass());
                if (!"modifier_dark_carnival_game_mode_modifier".equals(mname)) continue;

                CogUpgrade cu = new CogUpgrade();
                cu.id = mod.hasAttackSpeed() ? mod.getAttackSpeed() : -1;
                cu.val = mod.getCustomFloatValuesCount() > 0 ? round2(mod.getCustomFloatValues(0)) : 0.0;
                cu.mult = mod.getCustomFloatValuesCount() > 1 ? round2(mod.getCustomFloatValues(1)) : 1.0;
                perPlayer[slot].put(cu.id, cu);
                foundTotal++;
            } catch (Exception ignored) {
            }
        }

        if (foundTotal > 0 || handleToSlot.size() == NUM_PLAYERS) {
            for (int p = 0; p < NUM_PLAYERS; p++) {
                List<CogUpgrade> list = new ArrayList<>(perPlayer[p].values());
                playerRows[p].cog_upgrade_count = list.size();
                playerRows[p].cog_upgrades_json = compactGson.toJson(list);
            }
            if (foundTotal > 0) cogUpgradesCaptured = true;
        }
    }

    /** Capture a player's equipped/backpack/stash inventory (slots 0..15) + socketed augments + prices/egg progress. */
    private List<EquippedItem> captureInventoryWithAugments(Context ctx, int slot) {
        List<EquippedItem> items = new ArrayList<>();
        Entities entities = ctx.getProcessor(Entities.class);
        if (entities == null) return items;

        Map<Integer, List<SocketedAugment>> itemSockets = new HashMap<>();
        if (affixManagerEntity != null) {
            for (int i = 0; i < 64; i++) {
                String ipfx = String.format("m_vecItemState.%04d.", i);
                Integer itemH = si(affixManagerEntity, ipfx + "m_hItem");
                if (itemH == null) break;
                if (itemH <= 0 || itemH == NULL_HANDLE) continue;
                List<SocketedAugment> augs = new ArrayList<>();
                for (int k = 0; k < 8; k++) {
                    Integer affH = si(affixManagerEntity, String.format("%sm_vecSocketState.%04d.m_hAffix", ipfx, k));
                    if (affH == null) break;
                    if (affH <= 0 || affH == NULL_HANDLE) continue;
                    Entity affEnt = entities.getByHandle(affH);
                    if (affEnt != null) {
                        SocketedAugment sa = new SocketedAugment();
                        sa.augment_name = resolveEntityNameFromTable(ctx, affEnt);
                        Integer lvl = si(affEnt, "m_iLevel");
                        sa.level = lvl != null ? lvl : 0;
                        Integer imb = si(affEnt, "m_nImbuedAbility");
                        sa.imbued_ability = imb != null ? zz(imb) : -1;
                        augs.add(sa);
                    }
                }
                if (!augs.isEmpty()) {
                    itemSockets.put(itemH, augs);
                }
            }
        }

        int heroH = slotToHeroHandle[slot];
        if (heroH <= 0 || heroH == NULL_HANDLE) return items;
        Entity hero = entities.getByHandle(heroH);
        if (hero == null) return items;

        for (int invSlot = 0; invSlot < 16; invSlot++) {
            Integer itemH = si(hero, String.format("m_hItems.%04d", invSlot));
            if (itemH == null || itemH <= 0 || itemH == NULL_HANDLE) continue;
            Entity itemEnt = entities.getByHandle(itemH);
            if (itemEnt == null) continue;
            EquippedItem ei = new EquippedItem();
            ei.inv_slot = invSlot;
            ei.entity_class = itemEnt.getDtClass().getDtName();
            ei.item_name = resolveEntityNameFromTable(ctx, itemEnt);
            Integer price = si(itemEnt, "m_nPurchasedPrice");
            if (price != null && price > 0) ei.purchased_price = price;
            Boolean tome = sb(itemEnt, "m_bUpgradedWithTome");
            if (Boolean.TRUE.equals(tome)) ei.upgraded_with_tome = true;
            Integer charges = si(itemEnt, "m_iCurrentCharges");
            if (charges != null && charges > 0) ei.charges = charges;
            Integer upgGoal = si(itemEnt, "m_nUpgradeGoal");
            if (upgGoal != null && upgGoal > 0) {
                ei.upgrade_goal = upgGoal;
                ei.upgrade_progress = si(itemEnt, "m_nUpgradeProgress");
            }
            List<SocketedAugment> augs = itemSockets.get(itemH);
            if (augs != null) ei.augments = augs;
            items.add(ei);
        }
        return items;
    }

    /** Capture hero combat stats & non-zero ability/talent levels entering a round. */
    private void captureHeroCombatBuild(Context ctx, int slot, PlayerRoundStateRow prs) {
        Entities entities = ctx.getProcessor(Entities.class);
        if (entities == null) return;
        int heroH = slotToHeroHandle[slot];
        if (heroH <= 0 || heroH == NULL_HANDLE) return;
        Entity hero = entities.getByHandle(heroH);
        if (hero == null) return;

        prs.max_hp_start = si(hero, "m_iMaxHealth");
        Float armor = sf(hero, "m_flPhysicalArmorValue");
        if (armor != null) prs.armor_start = round2(armor);
        Float mres = sf(hero, "m_flMagicalResistanceValue");
        if (mres != null) prs.magic_resist_start = round2(mres);
        Float str = sf(hero, "m_flStrengthTotal");
        if (str != null) prs.str_start = round2(str);
        Float agi = sf(hero, "m_flAgilityTotal");
        if (agi != null) prs.agi_start = round2(agi);
        Float intel = sf(hero, "m_flIntellectTotal");
        if (intel != null) prs.int_start = round2(intel);
        prs.dmg_min_start = si(hero, "m_iDamageMin");
        prs.dmg_max_start = si(hero, "m_iDamageMax");
        prs.dmg_bonus_start = si(hero, "m_iDamageBonus");
        Float regen = sf(hero, "m_flHealthThinkRegen");
        if (regen != null) prs.hp_regen_start = round2(regen);

        // Facet key on PlayerRow
        if (playerRows[slot].hero_facet_key == null) {
            Long fk = sl(hero, "m_iHeroFacetKey");
            if (fk != null && fk != 0L) playerRows[slot].hero_facet_key = fk;
        }

        List<AbilityState> abList = new ArrayList<>();
        String vecPrefix = hero.hasProperty("m_vecAbilities.0000") ? "m_vecAbilities." : "m_hAbilities.";
        for (int i = 0; i < 36; i++) {
            Integer abH = si(hero, String.format("%s%04d", vecPrefix, i));
            if (abH == null) break;
            if (abH <= 0 || abH == NULL_HANDLE) continue;
            Entity ab = entities.getByHandle(abH);
            if (ab == null) continue;
            Integer lvl = si(ab, "m_iLevel");
            if (lvl == null || lvl <= 0) continue;
            String abName = resolveEntityNameFromTable(ctx, ab);
            if (abName == null || abName.isEmpty()) abName = ab.getDtClass().getDtName();
            if ("dark_carnival_respawn".equals(abName) || "generic_hidden".equals(abName)) continue;
            AbilityState as = new AbilityState();
            as.name = abName;
            as.level = lvl;
            abList.add(as);
        }
        prs.abilities_after_offer_json = compactGson.toJson(abList);
    }

    // --- Event NPC Offer Tracking ---

    private void updateNpcTracker(Entity e, int tick) {
        String cls = e.getDtClass().getDtName();
        if (!cls.startsWith("CDOTA_DarkCarnival_FunhouseEventNPC_")) return;
        String npcType = cls.replace("CDOTA_DarkCarnival_FunhouseEventNPC_", "");
        if ("FunhouseShopkeeper".equals(npcType)) return; // shop is already captured in shop_offers

        int handle = e.getHandle();
        NpcTracker tr = trackedNpcs.get(handle);
        if (tr == null) {
            int targetRound = (currentGameState == 6) ? (currentGameRound + 1) : Math.max(1, currentGameRound);
            tr = new NpcTracker(handle, npcType, targetRound, tick);
            trackedNpcs.put(handle, tr);
        }
        Boolean optRew = sb(e, "m_bOptionalObjectiveReward");
        if (Boolean.TRUE.equals(optRew)) tr.optionalObjectiveReward = true;

        for (int p = 0; p < NUM_PLAYERS; p++) {
            String ppfx = String.format("m_vecPlayerEventOptions.%04d.", p);
            Boolean interacted = sb(e, ppfx + "m_bInteracted");
            boolean isInteracted = Boolean.TRUE.equals(interacted);

            for (int k = 0; k < 8; k++) {
                String opfx = String.format("%sm_vecEventOptions.%04d.", ppfx, k);
                Integer stock = si(e, opfx + "m_nStock");
                if (stock == null) break;

                boolean isDismiss = Boolean.TRUE.equals(sb(e, opfx + "m_bDismiss"));
                String optName = ss(e, opfx + "m_sOptionName");
                String optDesc = ss(e, opfx + "m_sOptionDesc");
                if (optName == null) optName = "";
                if (optDesc == null) optDesc = "";
                Integer rawAb1 = si(e, opfx + "m_nAbilityID");
                int ab1 = rawAb1 != null ? zz(rawAb1) : -1;
                Integer rawAb2 = si(e, opfx + "m_nAbilityID2");
                int ab2 = rawAb2 != null ? zz(rawAb2) : -1;

                // Skip empty placeholder slots
                if (isDismiss && optName.isEmpty() && optDesc.isEmpty() && ab1 <= 0) continue;

                EventNpcOfferRow row = tr.optionsBySlot[p].get(k);
                if (row == null) {
                    row = new EventNpcOfferRow();
                    row.match_id = matchId;
                    row.round_number = tr.roundNumber;
                    row.slot = p;
                    row.hero_name = slotToHeroName[p];
                    row.npc_handle = handle;
                    row.npc_type = npcType;
                    row.is_optional_objective_reward = tr.optionalObjectiveReward;
                    row.spawn_tick = tr.spawnTick;
                    row.option_index = k;
                    row.option_name = optName;
                    row.option_desc = optDesc;
                    row.ability_id = ab1;
                    row.ability_id_2 = ab2;
                    Integer abLvl = si(e, opfx + "m_nAbilityLevel");
                    row.ability_level = abLvl != null ? abLvl : 0;
                    Integer gCost = si(e, opfx + "m_nGoldCost");
                    row.gold_cost = gCost != null ? gCost : 0;
                    Integer gRew = si(e, opfx + "m_nGoldReward");
                    row.gold_reward = gRew != null ? gRew : 0;
                    Integer tCost = si(e, opfx + "m_nTicketCost");
                    row.ticket_cost = tCost != null ? tCost : 0;
                    Integer eld = si(e, opfx + "m_unEldritchModifierID");
                    row.eldritch_modifier_id = eld != null ? eld : 0;
                    Integer arc = si(e, opfx + "m_unArcanaCardID");
                    row.arcana_card_id = arc != null ? arc : 0;
                    row.is_dismiss = isDismiss;
                    row.initial_stock = stock;
                    row.final_stock = stock;
                    row.interacted = isInteracted;
                    tr.optionsBySlot[p].put(k, row);
                } else {
                    row.is_optional_objective_reward = tr.optionalObjectiveReward;
                    if (row.hero_name == null) row.hero_name = slotToHeroName[p];
                    if (row.option_name.isEmpty() && !optName.isEmpty()) row.option_name = optName;
                    if (row.option_desc.isEmpty() && !optDesc.isEmpty()) row.option_desc = optDesc;
                    if (row.ability_id <= 0 && ab1 > 0) row.ability_id = ab1;
                    if (stock > row.initial_stock) row.initial_stock = stock;
                    row.final_stock = Math.min(row.final_stock, stock);
                    row.interacted = row.interacted || isInteracted;
                }
            }
        }
    }

    // --- Offer Phase Capture ---

    private PendingOffer startPendingOffer(String sourcePhase, int tick) {
        PendingOffer po = new PendingOffer();
        po.sourcePhase = sourcePhase;
        po.startTick = tick;
        po.endTick = tick;
        for (int p = 0; p < NUM_PLAYERS; p++) {
            PlayerRoundStateRow prs = new PlayerRoundStateRow();
            prs.match_id = matchId;
            prs.slot = p;
            prs.hero_name = slotToHeroName[p];
            prs.offer_gold_start = getPlayerGold(p);
            prs.offer_nw_start = getPlayerNetWorth(p);
            po.prevGold[p] = prs.offer_gold_start;
            if (gameModeEntity != null) {
                String pfx = String.format("m_vecPlayerData.%04d.", p);
                prs.tickets_start = si(gameModeEntity, pfx + "m_nCarnivalTickets");
                prs.free_rerolls_start = si(gameModeEntity, pfx + "m_nFreeRerollsRemaining");
                prs.reroll_cost_start = si(gameModeEntity, pfx + "m_nRerollCost");
                Integer rolls = si(gameModeEntity, pfx + "m_nShopRollCount");
                po.startRollCount[p] = rolls != null ? rolls : 0;
                Integer rawLock = si(gameModeEntity, pfx + "m_nLockedShopItemMask");
                prs.locked_mask_start = rawLock;
                int cardLock = (rawLock != null ? rawLock : 0) & CARD_LOCK_MASK_BITS;
                po.startCardLockMask[p] = cardLock;
                po.prevCardLockMask[p] = cardLock;
                List<Integer> pool = readItemPool(gameModeEntity, p);
                prs.item_pool_size_start = pool.size();
                prs.item_pool_ids_start_json = compactGson.toJson(pool);
            }
            po.playerRows[p] = prs;
            po.npcsPerPlayer[p] = new LinkedHashSet<>();
            po.newSouvenirs[p] = new ArrayList<>();
            po.offerRows[p] = new ArrayList<>();
            po.activeRollRows[p] = new ArrayList<>();
            po.rollPools[p] = new ArrayList<>();
            Arrays.fill(po.activeCardIds[p], -1);
            Arrays.fill(po.activeLtoIds[p], -1);
            Arrays.fill(po.activeScrollIds[p], -1);
            Arrays.fill(po.activeRecipeIds[p], -1);
        }
        return po;
    }

    private List<ShopOfferRow> captureRollRows(Entity gm, int slot, int rollNum, int tick, int targetRound) {
        List<ShopOfferRow> rows = new ArrayList<>();
        String pfx = String.format("m_vecPlayerData.%04d.", slot);
        Integer rawLock = si(gm, pfx + "m_nLockedShopItemMask");
        int lockMask = (rawLock != null ? rawLock : 0) & CARD_LOCK_MASK_BITS;

        int activeCols = 0;
        for (int c = 0; c < 8; c++) {
            String spfx = String.format("%sm_vecShopItems.%04d.", pfx, c);
            Integer rawItem = si(gm, spfx + "m_nItemID");
            if (rawItem == null) break;
            int parentId = zz(rawItem);
            if (parentId <= 0) continue;
            activeCols++;

            Integer rawRecipe = si(gm, spfx + "m_nRecipeID");
            int recipeId = rawRecipe != null ? zz(rawRecipe) : -1;
            boolean cardLocked = ((lockMask & (1 << c)) != 0) || Boolean.TRUE.equals(sb(gm, spfx + "m_bLocked"));

            ShopOfferRow hdr = new ShopOfferRow();
            hdr.match_id = matchId;
            hdr.round_number = targetRound;
            hdr.slot = slot;
            hdr.roll_number = rollNum;
            hdr.tick = tick;
            hdr.offer_kind = "shop_item_header";
            hdr.card_slot = c;
            hdr.component_index = -1;
            hdr.parent_item_id = parentId;
            hdr.parent_item_name = itemNames.get(parentId);
            hdr.recipe_id = recipeId;
            hdr.item_id = parentId;
            hdr.item_name = itemNames.get(parentId);
            hdr.affix_id = -1;
            hdr.eldritch_affix_id = -1;
            hdr.bought = Boolean.TRUE.equals(sb(gm, spfx + "m_bBought"));
            hdr.locked = cardLocked;
            rows.add(hdr);

            for (int k = 0; k < 6; k++) {
                String cpfx = String.format("%sm_vecComponents.%04d.", spfx, k);
                Integer rawComp = si(gm, cpfx + "m_nItemID");
                if (rawComp == null) break;
                int compId = zz(rawComp);
                if (compId <= 0) continue;
                rows.add(readSingleOfferRow(gm, cpfx, targetRound, slot, rollNum, tick,
                        "shop_item_component", c, k, parentId, recipeId, cardLocked));
            }
        }
        if (activeCols > playerRows[slot].max_shop_columns) {
            playerRows[slot].max_shop_columns = activeCols;
        }

        readExtraOfferRows(gm, pfx + "m_vecLimitedTimeOffers", "limited_time_offer",
                targetRound, slot, rollNum, tick, rows);
        readExtraOfferRows(gm, pfx + "m_vecEnchantmentScrollOffers", "enchantment_scroll",
                targetRound, slot, rollNum, tick, rows);
        readExtraOfferRows(gm, pfx + "m_vecRecipes", "recipe",
                targetRound, slot, rollNum, tick, rows);

        return rows;
    }

    private void readExtraOfferRows(Entity gm, String vecPrefix, String kind,
                                    int targetRound, int slot, int rollNum, int tick,
                                    List<ShopOfferRow> out) {
        for (int i = 0; i < 8; i++) {
            String ipfx = String.format("%s.%04d.", vecPrefix, i);
            Integer rawItem = si(gm, ipfx + "m_nItemID");
            if (rawItem == null) break;
            int itemId = zz(rawItem);
            if (itemId <= 0) continue;
            out.add(readSingleOfferRow(gm, ipfx, targetRound, slot, rollNum, tick,
                    kind, i, -1, -1, -1, false));
        }
    }

    private ShopOfferRow readSingleOfferRow(Entity gm, String pfx, int targetRound, int slot,
                                            int rollNum, int tick, String kind, int cardSlot,
                                            int compIdx, int parentId, int recipeId, boolean cardLocked) {
        ShopOfferRow r = new ShopOfferRow();
        r.match_id = matchId;
        r.round_number = targetRound;
        r.slot = slot;
        r.roll_number = rollNum;
        r.tick = tick;
        r.offer_kind = kind;
        r.card_slot = cardSlot;
        r.component_index = compIdx;
        r.parent_item_id = parentId;
        r.parent_item_name = parentId > 0 ? itemNames.get(parentId) : null;
        r.recipe_id = recipeId;
        Integer rawItem = si(gm, pfx + "m_nItemID");
        r.item_id = rawItem != null ? zz(rawItem) : -1;
        r.item_name = itemNames.get(r.item_id);
        Integer rawAff = si(gm, pfx + "m_nAffixID");
        r.affix_id = rawAff != null ? zz(rawAff) : -1;
        Integer affLvl = si(gm, pfx + "m_nAffixLevel");
        r.affix_level = affLvl != null ? affLvl : 0;
        Integer rawEld = si(gm, pfx + "m_nEldritchAffixID");
        r.eldritch_affix_id = rawEld != null ? zz(rawEld) : -1;
        Integer rar = si(gm, pfx + "m_nRarityID");
        r.rarity_id = rar != null ? rar : 0;
        Float disc = sf(gm, pfx + "m_flPriceDiscount");
        r.price_discount = disc != null ? disc : 0f;
        r.is_souvenir = Boolean.TRUE.equals(sb(gm, pfx + "m_bSouvenir"));
        r.bought = Boolean.TRUE.equals(sb(gm, pfx + "m_bBought"));
        r.locked = cardLocked || Boolean.TRUE.equals(sb(gm, pfx + "m_bLocked"));
        return r;
    }

    private static int cardLockMaskForCols(int activeCols) {
        int cols = Math.max(1, Math.min(8, activeCols));
        return (1 << cols) - 1;
    }

    /** Check extra offer vector (LTO/scroll/recipe) for replacement-or-removal purchases without a reroll. */
    private void checkExtraSlotReplacement(Entity gm, String pfx, String vecName, String kind,
                                           int[] activeIds, PendingOffer po, int slot, int tick, int upcomingRound) {
        List<ShopOfferRow> active = po.activeRollRows[slot];
        if (active.isEmpty()) return;
        int rollNum = active.get(0).roll_number;

        int[] curIds = new int[8];
        for (int i = 0; i < 8; i++) {
            String ipfx = String.format("%s%s.%04d.", pfx, vecName, i);
            Integer raw = si(gm, ipfx + "m_nItemID");
            curIds[i] = raw != null ? zz(raw) : -1;
        }
        Integer curGold = getPlayerGold(slot);
        Integer prevGold = po.prevGold[slot];
        boolean goldSpent = (curGold != null && prevGold != null && curGold < prevGold);

        for (int i = 0; i < 8; i++) {
            int prevId = activeIds[i];
            int curId = curIds[i];
            if (prevId > 0 && curId != prevId) {
                // Guard against vector left-shifts: only treat prevId as gone if it disappeared from all slots.
                boolean stillPresent = false;
                for (int j = 0; j < 8; j++) {
                    if (curIds[j] == prevId) {
                        stillPresent = true;
                        break;
                    }
                }
                if (!stillPresent) {
                    // Recipes dynamically recompute on inventory changes; require gold spend (or explicit m_bBought)
                    // so passive removals/flickers never trigger false-positive purchases.
                    boolean allowInferBuy = !"recipe".equals(kind)
                            ? (goldSpent || curId > 0)
                            : goldSpent;
                    if (allowInferBuy) {
                        for (ShopOfferRow row : active) {
                            if (kind.equals(row.offer_kind) && row.card_slot == i && row.item_id == prevId) {
                                row.bought = true;
                            }
                        }
                    }
                }
            }
            if (curId > 0 && curId != prevId) {
                // Only record a new replacement offer if curId wasn't merely shifted from another active slot
                // and isn't already tracked unbought in the current roll.
                boolean wasInPrev = false;
                for (int j = 0; j < 8; j++) {
                    if (activeIds[j] == curId) {
                        wasInPrev = true;
                        break;
                    }
                }
                boolean alreadyActive = false;
                for (ShopOfferRow row : active) {
                    if (kind.equals(row.offer_kind) && row.item_id == curId && !row.bought) {
                        alreadyActive = true;
                        break;
                    }
                }
                if (!wasInPrev && !alreadyActive) {
                    String ipfx = String.format("%s%s.%04d.", pfx, vecName, i);
                    ShopOfferRow repl = readSingleOfferRow(gm, ipfx, upcomingRound, slot, rollNum, tick,
                            kind, i, -1, -1, -1, false);
                    po.offerRows[slot].add(repl);
                    active.add(repl);
                }
            }
        }
        System.arraycopy(curIds, 0, activeIds, 0, 8);
    }

    /** Refresh bought & locked flags on the active roll (including full-card & extra-slot replacement buys). */
    private void updateActiveRollState(Entity gm, int slot, PendingOffer po, int tick, int upcomingRound) {
        List<ShopOfferRow> active = po.activeRollRows[slot];
        if (active.isEmpty()) return;

        String pfx = String.format("m_vecPlayerData.%04d.", slot);
        Integer rawLock = si(gm, pfx + "m_nLockedShopItemMask");
        int lockMask = (rawLock != null ? rawLock : 0) & cardLockMaskForCols(po.activeCols[slot]);

        // Detect full-card completion/replacement buys
        for (int c = 0; c < 8; c++) {
            String spfx = String.format("%sm_vecShopItems.%04d.", pfx, c);
            Integer rawItem = si(gm, spfx + "m_nItemID");
            if (rawItem == null) break;
            int curId = zz(rawItem);
            int prevId = po.activeCardIds[slot][c];
            if (prevId > 0 && curId > 0 && curId != prevId) {
                for (ShopOfferRow row : active) {
                    if ("shop_item_header".equals(row.offer_kind) && row.card_slot == c && row.item_id == prevId) {
                        row.bought = true;
                    }
                }
                int rollNum = active.get(0).roll_number;
                List<ShopOfferRow> replacement = captureSingleCardRows(gm, pfx, c, upcomingRound, slot, rollNum, tick, lockMask);
                po.offerRows[slot].addAll(replacement);
                active.addAll(replacement);
                po.activeCardIds[slot][c] = curId;
            }
        }

        // Detect extra offer (LTO/scroll/recipe) replacement or removal buys
        checkExtraSlotReplacement(gm, pfx, "m_vecLimitedTimeOffers", "limited_time_offer",
                po.activeLtoIds[slot], po, slot, tick, upcomingRound);
        checkExtraSlotReplacement(gm, pfx, "m_vecEnchantmentScrollOffers", "enchantment_scroll",
                po.activeScrollIds[slot], po, slot, tick, upcomingRound);
        checkExtraSlotReplacement(gm, pfx, "m_vecRecipes", "recipe",
                po.activeRecipeIds[slot], po, slot, tick, upcomingRound);

        // Update bought/locked flags on matching rows
        for (ShopOfferRow row : active) {
            if ("shop_item_header".equals(row.offer_kind)) {
                String spfx = String.format("%sm_vecShopItems.%04d.", pfx, row.card_slot);
                Integer raw = si(gm, spfx + "m_nItemID");
                if (raw != null && zz(raw) == row.item_id) {
                    row.bought = row.bought || Boolean.TRUE.equals(sb(gm, spfx + "m_bBought"));
                    row.locked = ((lockMask & (1 << row.card_slot)) != 0) || Boolean.TRUE.equals(sb(gm, spfx + "m_bLocked"));
                }
            } else if ("shop_item_component".equals(row.offer_kind)) {
                String spfx = String.format("%sm_vecShopItems.%04d.", pfx, row.card_slot);
                Integer rawP = si(gm, spfx + "m_nItemID");
                if (rawP != null && zz(rawP) == row.parent_item_id) {
                    String cpfx = String.format("%sm_vecComponents.%04d.", spfx, row.component_index);
                    Integer rawC = si(gm, cpfx + "m_nItemID");
                    if (rawC != null && zz(rawC) == row.item_id) {
                        row.bought = row.bought || Boolean.TRUE.equals(sb(gm, cpfx + "m_bBought"));
                        row.locked = ((lockMask & (1 << row.card_slot)) != 0) || Boolean.TRUE.equals(sb(gm, cpfx + "m_bLocked"));
                    }
                }
            } else if ("limited_time_offer".equals(row.offer_kind)) {
                String lpfx = String.format("%sm_vecLimitedTimeOffers.%04d.", pfx, row.card_slot);
                Integer raw = si(gm, lpfx + "m_nItemID");
                if (raw != null && zz(raw) == row.item_id) {
                    row.bought = row.bought || Boolean.TRUE.equals(sb(gm, lpfx + "m_bBought"));
                }
            } else if ("enchantment_scroll".equals(row.offer_kind)) {
                String epfx = String.format("%sm_vecEnchantmentScrollOffers.%04d.", pfx, row.card_slot);
                Integer raw = si(gm, epfx + "m_nItemID");
                if (raw != null && zz(raw) == row.item_id) {
                    row.bought = row.bought || Boolean.TRUE.equals(sb(gm, epfx + "m_bBought"));
                }
            } else if ("recipe".equals(row.offer_kind)) {
                String rpfx = String.format("%sm_vecRecipes.%04d.", pfx, row.card_slot);
                Integer raw = si(gm, rpfx + "m_nItemID");
                if (raw != null && zz(raw) == row.item_id) {
                    row.bought = row.bought || Boolean.TRUE.equals(sb(gm, rpfx + "m_bBought"));
                }
            }
        }
    }

    private List<ShopOfferRow> captureSingleCardRows(Entity gm, String pfx, int c, int targetRound,
                                                     int slot, int rollNum, int tick, int lockMask) {
        List<ShopOfferRow> rows = new ArrayList<>();
        String spfx = String.format("%sm_vecShopItems.%04d.", pfx, c);
        Integer rawItem = si(gm, spfx + "m_nItemID");
        if (rawItem == null) return rows;
        int parentId = zz(rawItem);
        if (parentId <= 0) return rows;
        Integer rawRecipe = si(gm, spfx + "m_nRecipeID");
        int recipeId = rawRecipe != null ? zz(rawRecipe) : -1;
        boolean cardLocked = ((lockMask & (1 << c)) != 0) || Boolean.TRUE.equals(sb(gm, spfx + "m_bLocked"));

        ShopOfferRow hdr = new ShopOfferRow();
        hdr.match_id = matchId;
        hdr.round_number = targetRound;
        hdr.slot = slot;
        hdr.roll_number = rollNum;
        hdr.tick = tick;
        hdr.offer_kind = "shop_item_header";
        hdr.card_slot = c;
        hdr.component_index = -1;
        hdr.parent_item_id = parentId;
        hdr.parent_item_name = itemNames.get(parentId);
        hdr.recipe_id = recipeId;
        hdr.item_id = parentId;
        hdr.item_name = itemNames.get(parentId);
        hdr.affix_id = -1;
        hdr.eldritch_affix_id = -1;
        hdr.bought = Boolean.TRUE.equals(sb(gm, spfx + "m_bBought"));
        hdr.locked = cardLocked;
        rows.add(hdr);

        for (int k = 0; k < 6; k++) {
            String cpfx = String.format("%sm_vecComponents.%04d.", spfx, k);
            Integer rawComp = si(gm, cpfx + "m_nItemID");
            if (rawComp == null) break;
            int compId = zz(rawComp);
            if (compId <= 0) continue;
            rows.add(readSingleOfferRow(gm, cpfx, targetRound, slot, rollNum, tick,
                    "shop_item_component", c, k, parentId, recipeId, cardLocked));
        }
        return rows;
    }

    private void snapshotPendingOfferPlayers(Context ctx, Entity gm, PendingOffer po, int tick) {
        Entities entities = ctx.getProcessor(Entities.class);
        for (int p = 0; p < NUM_PLAYERS; p++) {
            PlayerRoundStateRow prs = po.playerRows[p];
            if (prs.hero_name == null) prs.hero_name = slotToHeroName[p];
            prs.offer_gold_end = getPlayerGold(p);
            prs.offer_nw_end = getPlayerNetWorth(p);

            String pfx = String.format("m_vecPlayerData.%04d.", p);
            prs.tickets_end = si(gm, pfx + "m_nCarnivalTickets");
            prs.free_rerolls_end = si(gm, pfx + "m_nFreeRerollsRemaining");
            prs.reroll_cost_end = si(gm, pfx + "m_nRerollCost");
            prs.rerolls_purchased = si(gm, pfx + "m_nRerollsPurchased");
            prs.lives_purchased = si(gm, pfx + "m_nLivesPuchased");
            prs.tomes_purchased = si(gm, pfx + "m_nTomesPuchased");
            Integer rawSelSouv = si(gm, pfx + "m_nSelectedSouvenir");
            if (rawSelSouv != null) prs.selected_souvenir = zz(rawSelSouv);

            Integer mask = si(gm, pfx + "m_nLockedShopItemMask");
            if (mask != null) {
                prs.locked_mask_end = mask;
                int cardMask = mask & cardLockMaskForCols(po.activeCols[p]);
                prs.card_lock_mask_end = cardMask;
                if (!po.rollPools[p].isEmpty() && (cardMask & ~po.prevCardLockMask[p]) != 0) {
                    prs.pinned_any_in_offer = true;
                }
                po.prevCardLockMask[p] = cardMask;
            }
            po.prevGold[p] = prs.offer_gold_end;
            // Exact rerolls in this shop visit: distinct shop rolls captured minus the initial roll
            prs.rerolls_in_offer = Math.max(0, po.rollPools[p].size() - 1);
            prs.tome_bought = prs.tome_bought || Boolean.TRUE.equals(sb(gm, pfx + "m_bTomePurchasedThisRound"));
            prs.life_bought = prs.life_bought || Boolean.TRUE.equals(sb(gm, pfx + "m_bLifePurchasedThisRound"));
            prs.shard_purchased = Boolean.TRUE.equals(sb(gm, pfx + "m_bShardPurchased"));
            prs.scepter_purchased = Boolean.TRUE.equals(sb(gm, pfx + "m_bScepterPurchased"));
            prs.gold_debt = si(gm, pfx + "m_nGoldDebt");
            prs.item_pool_size_end = readItemPool(gm, p).size();

            // Active Event NPC interaction
            Integer npcH = si(gm, pfx + "m_hActiveEventNPC");
            if (npcH != null && npcH > 0 && npcH != NULL_HANDLE && entities != null) {
                Entity npc = entities.getByHandle(npcH);
                if (npc != null) {
                    po.npcsPerPlayer[p].add(npc.getDtClass().getDtName()
                            .replace("CDOTA_DarkCarnival_FunhouseEventNPC_", ""));
                }
            }

            // New Souvenirs (m_vecRelics) acquired
            for (int i = 0; i < 16; i++) {
                String rpfx = String.format("%sm_vecRelics.%04d.", pfx, i);
                Integer h = si(gm, rpfx + "m_hRelic");
                if (h == null) break;
                if (h > 0 && h != NULL_HANDLE && seenRelicHandles.get(p).add(h)) {
                    SouvenirInfo siObj = new SouvenirInfo();
                    siObj.handle = h;
                    siObj.entity_class = handleToClass.get(h);
                    if (siObj.entity_class == null && entities != null) {
                        Entity re = entities.getByHandle(h);
                        if (re != null) siObj.entity_class = re.getDtClass().getDtName();
                    }
                    Integer eld = si(gm, rpfx + "m_unEldritchModifierID");
                    siObj.eldritch_modifier_id = eld != null ? eld : 0;
                    po.newSouvenirs[p].add(siObj);
                }
            }
        }
    }

    private RoundRow ensureRound(int roundNum, int encId, String room, int tick) {
        RoundRow rr = roundsByNum.get(roundNum);
        if (rr == null) {
            rr = new RoundRow();
            rr.match_id = matchId;
            rr.round_number = roundNum;
            rr.encounter_id = encId;
            rr.room_name = room;
            rr.act = computeAct(roundNum);
            rr.is_boss_round = isBossRoom(room, roundNum);
            rr.is_minigame_round = isMinigameRoom(room, roundNum);
            rr.combat_start_tick = tick;
            rr.combat_end_tick = tick;
            roundsByNum.put(roundNum, rr);

            PlayerRoundStateRow[] arr = new PlayerRoundStateRow[NUM_PLAYERS];
            for (int p = 0; p < NUM_PLAYERS; p++) {
                PlayerRoundStateRow prs = new PlayerRoundStateRow();
                prs.match_id = matchId;
                prs.round_number = roundNum;
                prs.slot = p;
                prs.hero_name = slotToHeroName[p];
                prs.combat_gold_start = getPlayerGold(p);
                prs.combat_nw_start = getPlayerNetWorth(p);
                arr[p] = prs;
            }
            prsByRound.put(roundNum, arr);
        }
        if ((rr.room_name == null || rr.room_name.isEmpty()) && room != null && !room.isEmpty()) {
            rr.room_name = room;
            rr.is_boss_round = isBossRoom(room, roundNum);
            rr.is_minigame_round = isMinigameRoom(room, roundNum);
        }
        if (rr.encounter_id == 0 && encId != 0) rr.encounter_id = encId;
        return rr;
    }

    private void attachPendingOfferToRound(Context ctx, RoundRow rr, PendingOffer po, int tick) {
        po.endTick = tick;
        rr.offer_source_phase = po.sourcePhase;
        rr.offer_start_tick = po.startTick;
        rr.offer_end_tick = po.endTick;
        rr.offer_duration_sec = round2((po.endTick - po.startTick) / TICKS_PER_SEC);

        PlayerRoundStateRow[] roundPlayers = prsByRound.get(rr.round_number);
        for (int p = 0; p < NUM_PLAYERS; p++) {
            PlayerRoundStateRow src = po.playerRows[p];
            src.round_number = rr.round_number;
            if (src.hero_name == null) src.hero_name = slotToHeroName[p];
            src.event_npcs_json = compactGson.toJson(po.npcsPerPlayer[p]);
            for (SouvenirInfo s : po.newSouvenirs[p]) {
                if (s.entity_class == null) s.entity_class = handleToClass.get(s.handle);
            }
            src.souvenirs_acquired_json = compactGson.toJson(po.newSouvenirs[p]);
            src.inventory_after_offer_json = compactGson.toJson(captureInventoryWithAugments(ctx, p));
            src.item_pool_per_roll_json = compactGson.toJson(po.rollPools[p]);
            captureHeroCombatBuild(ctx, p, src);
            src.combat_gold_start = getPlayerGold(p);
            src.combat_nw_start = getPlayerNetWorth(p);
            roundPlayers[p] = src;

            for (ShopOfferRow sor : po.offerRows[p]) {
                sor.round_number = rr.round_number;
                allShopOfferRows.add(sor);
            }
        }
    }

    private void finalizeCombatRound(int roundNum, int tick) {
        RoundRow rr = roundsByNum.get(roundNum);
        if (rr == null) return;
        rr.combat_end_tick = tick;
        rr.combat_duration_sec = round2((rr.combat_end_tick - rr.combat_start_tick) / TICKS_PER_SEC);
        if (rr.roshan_chase_tick != null) {
            rr.roshan_chase_duration_sec = round2((rr.combat_end_tick - rr.roshan_chase_tick) / TICKS_PER_SEC);
        }
        if (gameModeEntity != null) {
            rr.phase_time_left_end = si(gameModeEntity, "m_nPhaseTimeLeft");
        }
        rr.elites_spawned = roundElitesSpawned.getOrDefault(roundNum, 0);
        rr.elites_defeated = roundElitesDefeated.getOrDefault(roundNum, 0);
        rr.optional_objective_type = roundOptObjType.get(roundNum);
        rr.optional_objective_final_state = roundOptObjState.get(roundNum);

        if ("rolling_globe_arena".equals(rr.room_name) && rollingGlobeEntity != null) {
            Map<String, Object> mg = new LinkedHashMap<>();
            mg.put("type", "rolling_globe");
            List<Integer> coins = new ArrayList<>();
            for (int p = 0; p < NUM_PLAYERS; p++) {
                coins.add(si(rollingGlobeEntity, String.format("m_vecCoinsCaught.%04d", p)));
            }
            mg.put("coins_caught", coins);
            rr.minigame_stats_json = compactGson.toJson(mg);
        } else if ("player_battle_arena".equals(rr.room_name) && playerBattleArenaEntity != null) {
            Map<String, Object> mg = new LinkedHashMap<>();
            mg.put("type", "player_battle_arena");
            List<Integer> kills = new ArrayList<>();
            List<Integer> deaths = new ArrayList<>();
            List<Integer> goldDropped = new ArrayList<>();
            for (int p = 0; p < NUM_PLAYERS; p++) {
                kills.add(si(playerBattleArenaEntity, String.format("m_vecKills.%04d", p)));
                deaths.add(si(playerBattleArenaEntity, String.format("m_vecDeaths.%04d", p)));
                goldDropped.add(si(playerBattleArenaEntity, String.format("m_vecGoldDropped.%04d", p)));
            }
            mg.put("kills", kills);
            mg.put("deaths", deaths);
            mg.put("gold_dropped", goldDropped);
            rr.minigame_stats_json = compactGson.toJson(mg);
        }

        PlayerRoundStateRow[] arr = prsByRound.get(roundNum);
        if (arr != null) {
            for (int p = 0; p < NUM_PLAYERS; p++) {
                PlayerRoundStateRow prs = arr[p];
                if (prs.hero_name == null) prs.hero_name = slotToHeroName[p];
                prs.combat_gold_end = getPlayerGold(p);
                prs.combat_nw_end = getPlayerNetWorth(p);
                if (playerResourceEntity != null) {
                    prs.level_end = si(playerResourceEntity, String.format("m_vecPlayerTeamData.%04d.m_iLevel", p));
                }
                if (gameModeEntity != null) {
                    String pfx = String.format("m_vecPlayerData.%04d.", p);
                    prs.respawns_end = si(gameModeEntity, pfx + "m_nRespawnsLeft");
                    prs.auto_revive_gold_charged = si(gameModeEntity, pfx + "m_nAutoReviveGoldCharged");
                    prs.owes_life_for_revive = sb(gameModeEntity, pfx + "m_bOwesLifeForRevive");
                }
            }
        }
    }

    private void syncPlayers(Context ctx) {
        if (playerResourceEntity == null) return;
        Entities entities = ctx.getProcessor(Entities.class);
        Integer primaryEvIdx = si(playerResourceEntity, "m_nPrimaryEventIndex");

        for (int p = 0; p < NUM_PLAYERS; p++) {
            PlayerRow pr = playerRows[p];
            String pd = String.format("m_vecPlayerData.%04d.", p);
            String pt = String.format("m_vecPlayerTeamData.%04d.", p);
            String name = ss(playerResourceEntity, pd + "m_iszPlayerName");
            if (name != null && !name.isEmpty()) pr.name = name;
            Long steamId = sl(playerResourceEntity, pd + "m_iPlayerSteamID");
            if (steamId != null && steamId > 0) {
                pr.steam_id = steamId;
                pr.account_id = steamId - STEAM64_OFFSET;
            }
            Integer heroId = si(playerResourceEntity, pt + "m_nSelectedHeroID");
            if (heroId != null && heroId > 0) pr.hero_id = heroId;
            Integer facet = si(playerResourceEntity, pt + "m_nSelectedHeroFacet");
            if (facet != null) pr.selected_hero_facet = facet;
            Integer lvl = si(playerResourceEntity, pt + "m_iLevel");
            if (lvl != null) pr.final_level = lvl;
            Integer badgeXp = si(playerResourceEntity, pt + "m_unSelectedHeroBadgeXP");
            if (badgeXp != null && badgeXp > 0) pr.hero_badge_xp = badgeXp;
            Long guildId = sl(playerResourceEntity, pt + "m_unGuildID");
            if (guildId != null && guildId > 0) pr.guild_id = guildId;
            Boolean isPartyGuild = sb(playerResourceEntity, pt + "m_bIsPartyGuild");
            if (isPartyGuild != null) pr.is_party_guild = isPartyGuild;

            // Dark Carnival event level & points (m_nPrimaryEventIndex or m_iEventID == 54)
            if (pr.event_level == null) {
                int evIdx = (primaryEvIdx != null && primaryEvIdx >= 0) ? primaryEvIdx : -1;
                if (evIdx >= 0) {
                    String evPfx = String.format("%sm_vecPlayerEventData.%04d.", pt, evIdx);
                    Integer eLvl = si(playerResourceEntity, evPfx + "m_iEventLevel");
                    Integer ePts = si(playerResourceEntity, evPfx + "m_iEventPoints");
                    if (eLvl != null) pr.event_level = eLvl;
                    if (ePts != null) pr.event_points = ePts;
                } else {
                    for (int ei = 0; ei < 6; ei++) {
                        String evPfx = String.format("%sm_vecPlayerEventData.%04d.", pt, ei);
                        Integer eid = si(playerResourceEntity, evPfx + "m_iEventID");
                        if (eid == null) break;
                        if (eid == 54) {
                            pr.event_level = si(playerResourceEntity, evPfx + "m_iEventLevel");
                            pr.event_points = si(playerResourceEntity, evPfx + "m_iEventPoints");
                            break;
                        }
                    }
                }
            }

            Integer heroHandle = si(playerResourceEntity, pt + "m_hSelectedHero");
            if (heroHandle != null && heroHandle > 0 && heroHandle != NULL_HANDLE) {
                slotToHeroHandle[p] = heroHandle;
                if (entities != null) {
                    Entity heroEnt = entities.getByHandle(heroHandle);
                    if (heroEnt != null) {
                        if (pr.hero_facet_key == null) {
                            Long fk = sl(heroEnt, "m_iHeroFacetKey");
                            if (fk != null && fk != 0L) pr.hero_facet_key = fk;
                        }
                        if (slotToHeroName[p] == null) {
                            String heroName = resolveEntityNameFromTable(ctx, heroEnt);
                            if (heroName == null || heroName.isEmpty()) {
                                String dtName = heroEnt.getDtClass().getDtName();
                                if (dtName.startsWith("CDOTA_Unit_Hero_")) {
                                    String suffix = dtName.substring("CDOTA_Unit_Hero_".length())
                                            .replaceAll("([a-z])([A-Z])", "$1_$2")
                                            .toLowerCase();
                                    heroName = "npc_dota_hero_" + suffix;
                                }
                            }
                            if (heroName != null && !heroName.isEmpty()) {
                                slotToHeroName[p] = heroName;
                                heroNameToSlot.put(heroName, p);
                                pr.hero_name = heroName;
                            }
                        }
                    }
                }
            }
        }
    }

    private void handleGameMode(Context ctx, Entity e) {
        gameModeEntity = e;
        int tick = ctx.getTick();
        lastTick = tick;

        if (matchRow.random_seed == null) {
            matchRow.random_seed = si(e, "m_nRandomSeed");
        }

        Integer rVal = si(e, "m_nCurrentRoundNumber");
        Integer eVal = si(e, "m_nCurrentEncounterID");
        Integer sVal = si(e, "m_eCurrentGameState");
        int round = rVal != null ? rVal : currentGameRound;
        int enc = eVal != null ? eVal : currentEncounter;
        int state = sVal != null ? sVal : currentGameState;
        String room = ss(e, "m_sMinimapName");
        if (room == null) room = "";

        // Track Cog-board scalar proxies
        for (int p = 0; p < NUM_PLAYERS; p++) {
            String pfx = String.format("m_vecPlayerData.%04d.", p);
            PlayerRow pr = playerRows[p];
            if (round == 0 && pr.respawns_r0_start == null) {
                pr.respawns_r0_start = si(e, pfx + "m_nRespawnsLeft");
            }
            Integer fr = si(e, pfx + "m_nFreeRerollsRemaining");
            if (fr != null && fr > pr.max_free_rerolls_seen) pr.max_free_rerolls_seen = fr;
            Float lcr = sf(e, pfx + "m_flLifeCostReductionPct");
            if (lcr != null && lcr > pr.life_cost_reduction_pct) pr.life_cost_reduction_pct = lcr;
            Integer mrb = si(e, pfx + "m_nMaxRespawnsBonus");
            if (mrb != null && mrb > pr.max_respawns_bonus) pr.max_respawns_bonus = mrb;
        }

        // Start Round 0 Starting Room pending offer
        if (round == 0 && pendingOffer == null) {
            pendingOffer = startPendingOffer("starting_room", tick);
            for (int p = 0; p < NUM_PLAYERS; p++) {
                Integer r = si(e, String.format("m_vecPlayerData.%04d.m_nShopRollCount", p));
                lastSeenRollCount[p] = r != null ? r : 0;
            }
        }

        // Entering a new round (round >= 1)
        if (round > currentGameRound && round >= 1) {
            if (currentGameRound >= 1 && currentGameState != 6) {
                finalizeCombatRound(currentGameRound, tick);
            }
            RoundRow rr = ensureRound(round, enc, room, tick);
            currentCombatStartTick = tick;
            lastPositionSampleTick = -1000;

            if (round == 1) {
                for (int p = 0; p < NUM_PLAYERS; p++) {
                    if (playerRows[p].respawns_r1_start == null) {
                        playerRows[p].respawns_r1_start = si(e, String.format("m_vecPlayerData.%04d.m_nRespawnsLeft", p));
                    }
                }
                captureCogBoardUpgrades(ctx);
            }

            if (pendingOffer != null) {
                attachPendingOfferToRound(ctx, rr, pendingOffer, tick);
                pendingOffer = null;
            } else {
                PlayerRoundStateRow[] arr = prsByRound.get(round);
                for (int p = 0; p < NUM_PLAYERS; p++) {
                    arr[p].inventory_after_offer_json = compactGson.toJson(captureInventoryWithAugments(ctx, p));
                    captureHeroCombatBuild(ctx, p, arr[p]);
                }
            }
        }

        // Entering Airlock / Shop (STATE=6) after combat in round >= 1
        if (round >= 1 && state == 6 && currentGameState != 6) {
            finalizeCombatRound(round, tick);
            pendingOffer = startPendingOffer("airlock_after_round_" + round, tick);
        }

        currentGameRound = round;
        currentEncounter = enc;
        currentGameState = state;
        currentRoomName = room;

        if (round >= matchRow.max_round) {
            matchRow.max_round = round;
            if (!room.isEmpty()) matchRow.final_room = room;
        }

        // Track active combat round metrics
        if (round >= 1 && state != 6) {
            if (!cogUpgradesCaptured && state == 2) {
                captureCogBoardUpgrades(ctx);
            }
            RoundRow rr = ensureRound(round, enc, room, tick);
            rr.combat_end_tick = tick;
            if (state == 2 && rr.active_combat_tick == null) rr.active_combat_tick = tick;
            if (state == 4 && rr.roshan_chase_tick == null) rr.roshan_chase_tick = tick;

            Integer nEnemies = si(e, "m_nNumEnemies");
            if (nEnemies != null && nEnemies > rr.num_enemies) rr.num_enemies = nEnemies;
            Integer kills = si(e, "m_nEnemiesKilled");
            if (kills != null && kills > rr.enemies_killed) rr.enemies_killed = kills;
            Integer nBreak = si(e, "m_nNumBreakables");
            if (nBreak != null && nBreak > rr.num_breakables) rr.num_breakables = nBreak;
            Integer score = si(e, "m_nRoundScore");
            if (score != null && score > rr.round_score) rr.round_score = score;
            Integer maxScore = si(e, "m_nRoundMaxScore");
            if (maxScore != null && maxScore > rr.round_max_score) rr.round_max_score = maxScore;
            Integer goldRew = si(e, "m_nGoldRewarded");
            if (goldRew != null && goldRew > rr.gold_rewarded) rr.gold_rewarded = goldRew;
            Integer xpRew = si(e, "m_nXPRewarded");
            if (xpRew != null && xpRew > rr.xp_rewarded) rr.xp_rewarded = xpRew;
            Integer gIn = si(e, "m_nCombatGoldRolledOverIntoRound");
            if (gIn != null && gIn > rr.combat_gold_rolled_over_in) rr.combat_gold_rolled_over_in = gIn;
            Integer rollover = si(e, "m_nCombatGoldRollover");
            if (rollover != null && rollover > rr.combat_gold_rollover) rr.combat_gold_rollover = rollover;
            Integer xpIn = si(e, "m_nCombatXPRolledOverIntoRound");
            if (xpIn != null && xpIn > rr.combat_xp_rolled_over_in) rr.combat_xp_rolled_over_in = xpIn;
            Integer xpRoll = si(e, "m_nCombatXPRollover");
            if (xpRoll != null && xpRoll > rr.combat_xp_rollover) rr.combat_xp_rollover = xpRoll;

            if (rr.minimap_center_x == null) {
                double[] mc = svec2(e, "m_vMinimapCenter");
                if (mc != null) {
                    rr.minimap_center_x = round1(mc[0]);
                    rr.minimap_center_y = round1(mc[1]);
                }
                double[] ms = svec2(e, "m_vMinimapRoomSize");
                if (ms != null) {
                    rr.minimap_room_w = round1(ms[0]);
                    rr.minimap_room_h = round1(ms[1]);
                }
            }

            // Track Elite Mini-Bosses spawned & defeated in this round
            int spawned = 0;
            int defeated = 0;
            for (int i = 0; i < 8; i++) {
                String epfx = String.format("m_vecEliteObjectives.%04d.", i);
                Integer nameIdx = si(e, epfx + "m_nNameIndex");
                if (nameIdx == null) break;
                if (nameIdx > 0 || Boolean.TRUE.equals(sb(e, epfx + "m_bDefeated"))) {
                    spawned++;
                    if (Boolean.TRUE.equals(sb(e, epfx + "m_bDefeated"))) defeated++;
                }
            }
            if (spawned > roundElitesSpawned.getOrDefault(round, 0)) roundElitesSpawned.put(round, spawned);
            if (defeated > roundElitesDefeated.getOrDefault(round, 0)) roundElitesDefeated.put(round, defeated);
        }

        // Track offer phase (STATE=6) rolls, buys, pins, roll-by-roll pools, NPCs, souvenirs
        if (state == 6 && pendingOffer != null) {
            pendingOffer.endTick = tick;
            int upcomingRound = round + 1;
            for (int p = 0; p < NUM_PLAYERS; p++) {
                String pfx = String.format("m_vecPlayerData.%04d.", p);
                Integer rollCount = si(e, pfx + "m_nShopRollCount");
                if (rollCount != null && rollCount > lastSeenRollCount[p] && rollCount > 0) {
                    updateActiveRollState(e, p, pendingOffer, tick, upcomingRound);
                    List<ShopOfferRow> rollRows = captureRollRows(e, p, rollCount, tick, upcomingRound);
                    pendingOffer.offerRows[p].addAll(rollRows);
                    pendingOffer.activeRollRows[p] = new ArrayList<>(rollRows);

                    // Record roll-by-roll m_vecItemPool snapshot for Shop Simulator
                    RollPoolSnapshot rps = new RollPoolSnapshot();
                    rps.roll = rollCount;
                    rps.pool_ids = readItemPool(e, p);
                    pendingOffer.rollPools[p].add(rps);

                    Arrays.fill(pendingOffer.activeCardIds[p], -1);
                    Arrays.fill(pendingOffer.activeLtoIds[p], -1);
                    Arrays.fill(pendingOffer.activeScrollIds[p], -1);
                    Arrays.fill(pendingOffer.activeRecipeIds[p], -1);
                    int nCols = 0;
                    for (ShopOfferRow r : rollRows) {
                        if (r.card_slot < 0 || r.card_slot >= 8) continue;
                        switch (r.offer_kind) {
                            case "shop_item_header" -> {
                                pendingOffer.activeCardIds[p][r.card_slot] = r.item_id;
                                nCols = Math.max(nCols, r.card_slot + 1);
                            }
                            case "limited_time_offer" -> pendingOffer.activeLtoIds[p][r.card_slot] = r.item_id;
                            case "enchantment_scroll" -> pendingOffer.activeScrollIds[p][r.card_slot] = r.item_id;
                            case "recipe" -> pendingOffer.activeRecipeIds[p][r.card_slot] = r.item_id;
                        }
                    }
                    if (nCols > 0) pendingOffer.activeCols[p] = nCols;
                    lastSeenRollCount[p] = rollCount;
                } else {
                    updateActiveRollState(e, p, pendingOffer, tick, upcomingRound);
                }
            }
            snapshotPendingOfferPlayers(ctx, e, pendingOffer, tick);
        }
    }

    private void spillCombatBuffer() throws IOException {
        if (combatBuffer.isEmpty()) return;
        if (combatSpillWriter == null) {
            combatSpillPath = writers.newTempFile("combat_" + matchId);
            combatSpillWriter = Files.newBufferedWriter(combatSpillPath);
        }
        for (String line : combatBuffer) {
            combatSpillWriter.write(line);
            combatSpillWriter.newLine();
        }
        combatBuffer.clear();
    }

    private void spillPositionBuffer() throws IOException {
        if (positionBuffer.isEmpty()) return;
        if (positionSpillWriter == null) {
            positionSpillPath = writers.newTempFile("pos_" + matchId);
            positionSpillWriter = Files.newBufferedWriter(positionSpillPath);
        }
        for (String line : positionBuffer) {
            positionSpillWriter.write(line);
            positionSpillWriter.newLine();
        }
        positionBuffer.clear();
    }

    @Override
    public void close() throws IOException {
        IOException firstErr = null;
        if (combatSpillWriter != null) {
            try {
                combatSpillWriter.close();
            } catch (IOException e) {
                firstErr = e;
            }
            combatSpillWriter = null;
        }
        if (positionSpillWriter != null) {
            try {
                positionSpillWriter.close();
            } catch (IOException e) {
                if (firstErr == null) firstErr = e;
            }
            positionSpillWriter = null;
        }
        if (combatSpillPath != null) {
            Files.deleteIfExists(combatSpillPath);
            combatSpillPath = null;
        }
        if (positionSpillPath != null) {
            Files.deleteIfExists(positionSpillPath);
            positionSpillPath = null;
        }
        if (firstErr != null) throw firstErr;
    }

    // --- Spatial Position Sampling (every 3.0s during active combat & Roshan chase) ---

    private void emitPositionRow(Entity ent, int slot, String unitName, int tick) throws IOException {
        Integer cellX = si(ent, "CBodyComponent.m_cellX");
        Integer cellY = si(ent, "CBodyComponent.m_cellY");
        if (cellX == null || cellY == null) return;
        Float vecX = sf(ent, "CBodyComponent.m_vecX");
        Float vecY = sf(ent, "CBodyComponent.m_vecY");

        HeroPositionRow row = new HeroPositionRow();
        row.match_id = matchId;
        row.round_number = currentGameRound;
        row.encounter_id = currentEncounter;
        row.room_name = currentRoomName;
        row.game_state = currentGameState;
        row.tick = tick;
        row.time_in_round_sec = round2(Math.max(0, tick - currentCombatStartTick) / TICKS_PER_SEC);
        row.slot = slot;
        row.unit_name = unitName;
        row.x = round1(cellX * SOURCE2_CELL_SIZE + (vecX != null ? vecX : 0f) - SOURCE2_ORIGIN_OFFSET);
        row.y = round1(cellY * SOURCE2_CELL_SIZE + (vecY != null ? vecY : 0f) - SOURCE2_ORIGIN_OFFSET);
        row.hp = si(ent, "m_iHealth");
        row.max_hp = si(ent, "m_iMaxHealth");
        Float manaF = sf(ent, "m_flMana");
        row.mana = manaF != null ? Math.round(manaF) : null;
        Integer lifeState = si(ent, "m_lifeState");
        row.alive = (lifeState == null || lifeState == 0);

        positionBuffer.add(compactGson.toJson(row));
        positionRowsWritten++;
        if (positionBuffer.size() >= CHUNK_FLUSH_SIZE) {
            spillPositionBuffer();
        }
    }

    // --- Clarity Callbacks ---

    @OnMessage(Demo.CDemoFileHeader.class)
    public void onHeader(Demo.CDemoFileHeader msg) {
        if (matchRow.build_num == null) {
            matchRow.build_num = msg.getBuildNum();
            matchRow.game_dir = msg.getGameDirectory();
            matchRow.server_name = msg.getServerName();
        }
    }

    @OnMessage(Demo.CDemoFileInfo.class)
    public void onFileInfo(Demo.CDemoFileInfo msg) {
        matchRow.playback_time_sec = round2(msg.getPlaybackTime());
        if (msg.hasGameInfo() && msg.getGameInfo().hasDota()) {
            var d = msg.getGameInfo().getDota();
            if (d.hasEndTime() && d.getEndTime() > 0) {
                matchRow.end_time = Integer.toUnsignedLong(d.getEndTime());
            }
        }
    }

    @OnTickStart
    public void onTickStart(Context ctx, boolean synthetic) throws IOException {
        if (synthetic) return;
        int tick = ctx.getTick();
        if (currentGameRound < 1 || (currentGameState != 2 && currentGameState != 4)) return;
        if (tick - lastPositionSampleTick < POSITION_SAMPLE_INTERVAL_TICKS) return;
        lastPositionSampleTick = tick;

        Entities entities = ctx.getProcessor(Entities.class);
        if (entities == null) return;

        for (int p = 0; p < NUM_PLAYERS; p++) {
            int h = slotToHeroHandle[p];
            if (h <= 0 || h == NULL_HANDLE) continue;
            Entity hero = entities.getByHandle(h);
            if (hero != null) {
                emitPositionRow(hero, p, slotToHeroName[p], tick);
            }
        }
        if (!trackedBossHandles.isEmpty()) {
            Iterator<Map.Entry<Integer, String>> it = trackedBossHandles.entrySet().iterator();
            while (it.hasNext()) {
                var entry = it.next();
                Entity boss = entities.getByHandle(entry.getKey());
                if (boss == null) {
                    it.remove();
                    continue;
                }
                Integer life = si(boss, "m_lifeState");
                if (life != null && life != 0) continue;
                emitPositionRow(boss, -1, entry.getValue(), tick);
            }
        }
    }

    @OnEntityCreated
    public void onEntityCreated(Context ctx, Entity e) {
        String cls = e.getDtClass().getDtName();
        if (cls.startsWith("CDOTA_Item_DarkCarnival_")) {
            handleToClass.put(e.getHandle(), cls);
        }
        if (cls.startsWith("CDOTA_DarkCarnival_FunhouseEventNPC_")) {
            updateNpcTracker(e, ctx.getTick());
            return;
        }
        if (cls.startsWith("CDOTA_Unit_") || cls.startsWith("CDOTA_BaseNPC_")) {
            String entName = resolveEntityNameFromTable(ctx, e);
            if (isTrackedBossClassOrName(cls, entName)) {
                trackedBossHandles.put(e.getHandle(), (entName != null && !entName.isEmpty()) ? entName : cls);
            }
        }
        switch (cls) {
            case "CDOTA_DarkCarnival_GameMode" -> handleGameMode(ctx, e);
            case "CDOTA_DarkCarnival_AffixManager" -> affixManagerEntity = e;
            case "CDOTA_DataRadiant" -> dataRadiantEntity = e;
            case "CDOTA_PlayerResource" -> {
                playerResourceEntity = e;
                syncPlayers(ctx);
            }
            case "CDOTAGamerulesProxy" -> {
                Integer diff = si(e, "m_pGameRules.m_nCustomGameDifficulty");
                if (diff != null && diff > 0) matchRow.difficulty = diff;
                Integer win = si(e, "m_pGameRules.m_nGameWinner");
                if (win != null && win > 0) matchRow.winner_team = win;
            }
            case "CDOTA_DarkCarnival_FunhouseEvent_RollingGlobe" -> rollingGlobeEntity = e;
            case "CDOTA_DarkCarnival_FunhouseEvent_PlayerBattleArena" -> playerBattleArenaEntity = e;
            default -> {
                if (cls.startsWith("CDOTA_DarkCarnival_OptionalObjective_") && currentGameRound >= 1) {
                    roundOptObjType.put(currentGameRound, cls.replace("CDOTA_DarkCarnival_OptionalObjective_", ""));
                    Integer st = si(e, "m_eObjectiveState");
                    if (st != null) roundOptObjState.put(currentGameRound, st);
                }
            }
        }
    }

    @OnEntityUpdated
    public void onEntityUpdated(Context ctx, Entity e, FieldPath[] fp, int count) {
        String cls = e.getDtClass().getDtName();
        if (cls.startsWith("CDOTA_DarkCarnival_FunhouseEventNPC_")) {
            updateNpcTracker(e, ctx.getTick());
            return;
        }
        switch (cls) {
            case "CDOTA_DarkCarnival_GameMode" -> handleGameMode(ctx, e);
            case "CDOTA_DarkCarnival_AffixManager" -> affixManagerEntity = e;
            case "CDOTA_DataRadiant" -> dataRadiantEntity = e;
            case "CDOTA_PlayerResource" -> {
                playerResourceEntity = e;
                syncPlayers(ctx);
            }
            case "CDOTAGamerulesProxy" -> {
                Integer diff = si(e, "m_pGameRules.m_nCustomGameDifficulty");
                if (diff != null && diff > 0) matchRow.difficulty = diff;
                Integer win = si(e, "m_pGameRules.m_nGameWinner");
                if (win != null && win > 0) matchRow.winner_team = win;
            }
            default -> {
                if (cls.startsWith("CDOTA_DarkCarnival_OptionalObjective_") && currentGameRound >= 1) {
                    roundOptObjType.put(currentGameRound, cls.replace("CDOTA_DarkCarnival_OptionalObjective_", ""));
                    Integer st = si(e, "m_eObjectiveState");
                    if (st != null && st > roundOptObjState.getOrDefault(currentGameRound, -1)) {
                        roundOptObjState.put(currentGameRound, st);
                    }
                }
            }
        }
    }

    @OnEntityDeleted
    public void onEntityDeleted(Context ctx, Entity e) {
        trackedBossHandles.remove(e.getHandle());
    }

    @OnCombatLogEntry
    public void onCombatLogEntry(Context ctx, CombatLogEntry entry) throws IOException {
        int tick = ctx.getTick();
        lastTick = tick;

        String clType = entry.getType().name();
        if ("DOTA_COMBATLOG_PURCHASE".equals(clType)) {
            String tgt = entry.getTargetName();
            String item = entry.getValueName();
            Integer slot = tgt != null ? heroNameToSlot.get(tgt) : null;
            if (slot != null && item != null) {
                PurchaseRow pr = new PurchaseRow();
                pr.match_id = matchId;
                pr.round_number = (currentGameState == 6) ? (currentGameRound + 1) : currentGameRound;
                pr.game_state = currentGameState;
                pr.tick = tick;
                pr.slot = slot;
                pr.hero_name = tgt;
                pr.item_name = item;
                purchaseRows.add(pr);
            }
            return;
        }

        String evType = switch (clType) {
            case "DOTA_COMBATLOG_DAMAGE" -> "damage";
            case "DOTA_COMBATLOG_HEAL" -> "heal";
            case "DOTA_COMBATLOG_DEATH" -> "death";
            case "DOTA_COMBATLOG_GOLD" -> "gold";
            case "DOTA_COMBATLOG_ABILITY" -> "ability";
            case "DOTA_COMBATLOG_ITEM" -> "item";
            case "DOTA_COMBATLOG_CRITICAL_DAMAGE" -> "crit";
            case "DOTA_COMBATLOG_MODIFIER_ADD" -> "modifier_add";
            case "DOTA_COMBATLOG_MODIFIER_REMOVE" -> "modifier_remove";
            default -> null;
        };
        if (evType == null) return;

        String infl = entry.hasInflictorName() ? entry.getInflictorName() : null;
        if ("modifier_add".equals(evType) || "modifier_remove".equals(evType)) {
            if (!isInterestingModifier(entry, infl)) return;
        }

        if ("death".equals(evType)) {
            String tgt = entry.getTargetName();
            if ("npc_dota_boss_cogliacci".equals(tgt)) {
                matchRow.cogliacci_killed = true;
            }
        }

        CombatEventRow row = new CombatEventRow();
        row.match_id = matchId;
        row.round_number = currentGameRound;
        row.encounter_id = currentEncounter;
        row.room_name = currentRoomName;
        row.game_state = currentGameState;
        row.tick = tick;
        row.time_in_round_sec = round2(Math.max(0, tick - currentCombatStartTick) / TICKS_PER_SEC);
        row.event_type = evType;
        row.attacker = entry.hasAttackerName() ? entry.getAttackerName() : null;
        row.attacker_is_hero = entry.hasAttackerHero() && entry.isAttackerHero();
        row.attacker_is_illusion = entry.hasAttackerIllusion() && entry.isAttackerIllusion();
        row.target = entry.hasTargetName() ? entry.getTargetName() : null;
        row.target_is_hero = entry.hasTargetHero() && entry.isTargetHero();
        row.target_is_illusion = entry.hasTargetIllusion() && entry.isTargetIllusion();
        row.inflictor = ("dota_unknown".equals(infl) || infl == null || infl.isEmpty()) ? "auto_attack" : infl;
        if ("damage".equals(evType) || "crit".equals(evType)) {
            row.damage_type = entry.hasDamageType() ? damageTypeName(entry.getDamageType()) : "untyped";
            row.damage_category = damageCatName(entry);
            row.is_spell_attack = entry.hasSpellGeneratedAttack() && entry.isSpellGeneratedAttack();
        }
        if ("gold".equals(evType) && entry.hasGoldReason()) {
            row.gold_reason = entry.getGoldReason();
        }
        if (("modifier_add".equals(evType) || "modifier_remove".equals(evType)) && entry.hasModifierDuration()) {
            float md = entry.getModifierDuration();
            if (md >= 0f && md < 1e6f) row.modifier_duration = round2(md);
        }
        row.value = entry.hasValue() ? entry.getValue() : 0;
        row.target_hp_after = entry.hasHealth() ? entry.getHealth() : null;
        row.is_lifesteal = entry.hasHealFromLifesteal() && entry.isHealFromLifesteal();

        combatBuffer.add(compactGson.toJson(row));
        combatEventsWritten++;
        if (combatBuffer.size() >= CHUNK_FLUSH_SIZE) {
            spillCombatBuffer();
        }
    }

    private void flushMatch(Context ctx, double parseSecs) throws IOException {
        if (currentGameRound >= 1 && currentGameState != 6) {
            finalizeCombatRound(currentGameRound, lastTick);
        }
        if (!cogUpgradesCaptured) {
            captureCogBoardUpgrades(ctx);
        }

        // Close per-match spill writers before atomically appending to shared NDJSON tables
        if (combatSpillWriter != null) {
            combatSpillWriter.close();
            combatSpillWriter = null;
        }
        if (positionSpillWriter != null) {
            positionSpillWriter.close();
            positionSpillWriter = null;
        }

        // Atomically commit high-volume buffers only after full match parse succeeded
        writers.appendFileAndLines(writers.combatEvents, combatSpillPath, combatBuffer);
        combatBuffer.clear();
        writers.appendFileAndLines(writers.heroPositions, positionSpillPath, positionBuffer);
        positionBuffer.clear();

        Entities entities = ctx.getProcessor(Entities.class);
        if (gameModeEntity != null) {
            for (RoundRow rr : roundsByNum.values()) {
                String pfx = String.format("m_vecRoundProgress.%04d.", rr.round_number);
                rr.stars_earned = si(gameModeEntity, pfx + "m_nStarsEarned");
                rr.max_stars = si(gameModeEntity, pfx + "m_nMaxStars");
            }
            for (int p = 0; p < NUM_PLAYERS; p++) {
                List<SouvenirInfo> finalSouvs = new ArrayList<>();
                String pfx = String.format("m_vecPlayerData.%04d.m_vecRelics.", p);
                for (int i = 0; i < 16; i++) {
                    String rpfx = String.format("%s%04d.", pfx, i);
                    Integer h = si(gameModeEntity, rpfx + "m_hRelic");
                    if (h == null) break;
                    if (h > 0 && h != NULL_HANDLE) {
                        SouvenirInfo s = new SouvenirInfo();
                        s.handle = h;
                        s.entity_class = handleToClass.get(h);
                        if (s.entity_class == null && entities != null) {
                            Entity ent = entities.getByHandle(h);
                            if (ent != null) s.entity_class = ent.getDtClass().getDtName();
                        }
                        Integer eld = si(gameModeEntity, rpfx + "m_unEldritchModifierID");
                        s.eldritch_modifier_id = eld != null ? eld : 0;
                        finalSouvs.add(s);
                    }
                }
                playerRows[p].final_souvenirs_json = compactGson.toJson(finalSouvs);
            }
        }

        // Finalize Event NPC offers & compute picked flag
        List<String> npcLines = new ArrayList<>();
        for (NpcTracker tr : trackedNpcs.values()) {
            for (int p = 0; p < NUM_PLAYERS; p++) {
                for (EventNpcOfferRow row : tr.optionsBySlot[p].values()) {
                    if (row.hero_name == null) row.hero_name = slotToHeroName[p];
                    row.picked = (!row.is_dismiss) && (
                            (row.initial_stock > 0 && row.final_stock < row.initial_stock)
                                    || (row.initial_stock == 0 && row.interacted)
                    );
                    npcLines.add(compactGson.toJson(row));
                }
            }
        }

        matchRow.radiant_win = (matchRow.winner_team == 2);
        matchRow.total_ticks = lastTick;
        matchRow.duration_sec = round2(lastTick / TICKS_PER_SEC);
        matchRow.parse_time_sec = Math.round(parseSecs * 1000.0) / 1000.0;

        writers.writeLines(writers.matches, List.of(compactGson.toJson(matchRow)));

        List<String> pLines = new ArrayList<>(NUM_PLAYERS);
        for (PlayerRow pr : playerRows) pLines.add(compactGson.toJson(pr));
        writers.writeLines(writers.players, pLines);

        List<String> rLines = new ArrayList<>(roundsByNum.size());
        for (RoundRow rr : roundsByNum.values()) rLines.add(compactGson.toJson(rr));
        writers.writeLines(writers.rounds, rLines);

        List<String> prsLines = new ArrayList<>(prsByRound.size() * NUM_PLAYERS);
        for (PlayerRoundStateRow[] arr : prsByRound.values()) {
            for (PlayerRoundStateRow prs : arr) prsLines.add(compactGson.toJson(prs));
        }
        writers.writeLines(writers.playerRoundStates, prsLines);

        List<String> shopLines = new ArrayList<>(allShopOfferRows.size());
        for (ShopOfferRow sor : allShopOfferRows) shopLines.add(compactGson.toJson(sor));
        writers.writeLines(writers.shopOffers, shopLines);

        List<String> purLines = new ArrayList<>(purchaseRows.size());
        for (PurchaseRow pr : purchaseRows) purLines.add(compactGson.toJson(pr));
        writers.writeLines(writers.purchases, purLines);

        writers.writeLines(writers.eventNpcOffers, npcLines);
    }

    // --- CLI / Batch Multi-Threaded Driver ---

    private static Map<Integer, String> loadItemNames(Path path) {
        Map<Integer, String> map = new LinkedHashMap<>();
        if (!Files.exists(path)) return map;
        try {
            String raw = Files.readString(path);
            Map<String, String> parsed = new Gson().fromJson(raw, new TypeToken<Map<String, String>>() {}.getType());
            if (parsed != null) {
                for (var e : parsed.entrySet()) {
                    try {
                        map.put(Integer.parseInt(e.getKey()), e.getValue());
                    } catch (NumberFormatException ignored) {
                    }
                }
            }
        } catch (IOException ignored) {
        }
        return Collections.unmodifiableMap(map);
    }

    private static boolean isReplayFile(Path p) {
        if (!Files.isRegularFile(p)) return false;
        String name = p.getFileName().toString().toLowerCase();
        return name.endsWith(".dem") || name.endsWith(".dem.bz2")
                || name.endsWith(".dem.zst") || name.endsWith(".dem.gz");
    }

    private static long parseMatchId(Path path) {
        String name = path.getFileName().toString();
        name = name.replaceFirst("(?i)\\.dem(\\.bz2|\\.zst|\\.gz)?$", "");
        // Handle valve format "<match_id>_<salt>"
        int us = name.indexOf('_');
        if (us > 0) name = name.substring(0, us);
        try {
            return Long.parseLong(name);
        } catch (NumberFormatException e) {
            return 0L;
        }
    }

    static class ParseSummary {
        final Path file;
        final String codec;
        final double secs;
        final Integer difficulty;
        final boolean radiantWin;
        final int maxRound;
        final String finalRoom;
        final int offers;
        final int buys;
        final int npcRows;
        final int posRows;
        final int combatRows;
        final Throwable error;

        ParseSummary(Path file, String codec, double secs, MomParser p, Throwable error) {
            this.file = file;
            this.codec = codec;
            this.secs = secs;
            this.error = error;
            if (p != null) {
                this.difficulty = p.matchRow.difficulty;
                this.radiantWin = p.matchRow.radiant_win;
                this.maxRound = p.matchRow.max_round;
                this.finalRoom = p.matchRow.final_room;
                this.offers = p.allShopOfferRows.size();
                this.buys = p.purchaseRows.size();
                int npc = 0;
                for (NpcTracker tr : p.trackedNpcs.values()) {
                    for (int s = 0; s < NUM_PLAYERS; s++) npc += tr.optionsBySlot[s].size();
                }
                this.npcRows = npc;
                this.posRows = p.positionRowsWritten;
                this.combatRows = p.combatEventsWritten;
            } else {
                this.difficulty = null;
                this.radiantWin = false;
                this.maxRound = 0;
                this.finalRoom = null;
                this.offers = 0;
                this.buys = 0;
                this.npcRows = 0;
                this.posRows = 0;
                this.combatRows = 0;
            }
        }
    }

    public static void main(String[] args) throws Exception {
        Path inputPath = Path.of("replays");
        Path outDir = Path.of("output/layer1");
        Path fileListPath = null;
        Path failedOutPath = null;
        Path itemIdsPath = Path.of("data/item_ids.json");
        int threads = Math.min(10, Math.max(1, Runtime.getRuntime().availableProcessors() - 2));

        List<String> positional = new ArrayList<>();
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--threads", "-t" -> threads = Math.max(1, Integer.parseInt(args[++i]));
                case "--file-list" -> fileListPath = Path.of(args[++i]);
                case "--failed-out" -> failedOutPath = Path.of(args[++i]);
                case "--item-ids" -> itemIdsPath = Path.of(args[++i]);
                default -> positional.add(args[i]);
            }
        }
        if (positional.size() >= 1) inputPath = Path.of(positional.get(0));
        if (positional.size() >= 2) outDir = Path.of(positional.get(1));

        Map<Integer, String> itemNames = loadItemNames(itemIdsPath);

        List<Path> replayFiles = new ArrayList<>();
        if (fileListPath != null) {
            for (String line : Files.readAllLines(fileListPath)) {
                String trimmed = line.trim();
                if (!trimmed.isEmpty() && !trimmed.startsWith("#")) {
                    replayFiles.add(Path.of(trimmed));
                }
            }
        } else if (Files.isDirectory(inputPath)) {
            try (var stream = Files.list(inputPath)) {
                replayFiles = stream.filter(MomParser::isReplayFile).sorted().toList();
            }
        } else {
            replayFiles = List.of(inputPath);
        }

        if (replayFiles.isEmpty()) {
            throw new IllegalArgumentException("No replay files (.dem / .dem.bz2 / .dem.zst / .dem.gz) found in " + inputPath);
        }

        int workers = Math.min(threads, replayFiles.size());
        System.out.printf("Parsing %d replay(s) with %d worker thread(s) -> %s ...%n",
                replayFiles.size(), workers, outDir);
        long tAll = System.nanoTime();
        AtomicInteger doneCounter = new AtomicInteger(0);
        AtomicInteger failCounter = new AtomicInteger(0);
        List<String> failedFiles = Collections.synchronizedList(new ArrayList<>());
        int total = replayFiles.size();

        try (TableWriters writers = new TableWriters(outDir)) {
            ExecutorService pool = Executors.newFixedThreadPool(workers);
            List<Future<ParseSummary>> futures = new ArrayList<>(total);

            for (Path file : replayFiles) {
                futures.add(pool.submit(() -> {
                    long matchId = parseMatchId(file);
                    long t0 = System.nanoTime();
                    String codec = "?";
                    try (ReplaySourceHandle handle = openReplaySource(file);
                         MomParser parser = new MomParser(matchId, file.toString(), itemNames, writers)) {
                        codec = handle.codec;
                        SimpleRunner runner = new SimpleRunner(handle.source);
                        runner.runWith(parser);
                        double secs = (System.nanoTime() - t0) / 1e9;
                        parser.flushMatch(runner.getContext(), secs);
                        int idx = doneCounter.incrementAndGet();
                        ParseSummary sum = new ParseSummary(file, codec, secs, parser, null);
                        synchronized (System.out) {
                            System.out.printf(
                                    "  [%3d/%3d] %-20s (%-4s) | %.2fs | diff=%s win=%-5s maxR=%2d (%-16s) | shop=%4d npc=%3d pos=%3d combat=%5d%n",
                                    idx, total, file.getFileName(), codec, secs,
                                    sum.difficulty, sum.radiantWin, sum.maxRound, sum.finalRoom,
                                    sum.offers, sum.npcRows, sum.posRows, sum.combatRows
                            );
                        }
                        return sum;
                    } catch (Throwable t) {
                        double secs = (System.nanoTime() - t0) / 1e9;
                        int idx = doneCounter.incrementAndGet();
                        failCounter.incrementAndGet();
                        failedFiles.add(file.toAbsolutePath().normalize().toString());
                        synchronized (System.err) {
                            System.err.printf("  [%3d/%3d] FAILED %-20s (%s) after %.2fs: %s%n",
                                    idx, total, file.getFileName(), codec, secs, t);
                        }
                        return new ParseSummary(file, codec, secs, null, t);
                    }
                }));
            }

            pool.shutdown();
            for (Future<ParseSummary> f : futures) {
                f.get();
            }
        }

        if (failedOutPath != null) {
            if (failedOutPath.getParent() != null) {
                Files.createDirectories(failedOutPath.getParent());
            }
            List<String> sortedFailed = new ArrayList<>(failedFiles);
            Collections.sort(sortedFailed);
            Files.write(failedOutPath, sortedFailed);
        }

        double totalSecs = (System.nanoTime() - tAll) / 1e9;
        int ok = total - failCounter.get();
        System.out.printf("%nDone! Parsed %d/%d replays in %.2fs (wall avg %.2fs/replay, %.1f replays/sec) -> %s%n",
                ok, total, totalSecs, totalSecs / Math.max(1, ok), ok / Math.max(0.001, totalSecs), outDir);
        if (ok == 0) {
            System.exit(1);
        }
    }
}
