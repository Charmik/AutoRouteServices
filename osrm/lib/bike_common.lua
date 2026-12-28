-- Shared bicycle profile logic.
--
-- This module holds ALL the logic that used to live in bicycle.lua. A concrete
-- profile (road, gravel, ...) is produced by calling BikeCommon.make_profile(cfg),
-- passing a config table whose values are the only thing that differs between
-- profiles (speeds, surface tables, the allowed-surface gate, etc.).
--
-- The require block below intentionally assigns to GLOBALS (not locals), exactly
-- as the original bicycle.lua did: lib/way_handlers.lua, lib/measure.lua and
-- lib/relations.lua reference the global `Set` at load time, and lib/way_handlers
-- exposes the global `WayHandlers`. Keeping these global (and in this order, with
-- Set first) preserves the original load-time environment.

Set = require('lib/set')
Sequence = require('lib/sequence')
Handlers = require("lib/way_handlers")
Relations = require("lib/relations")
TrafficSignal = require("lib/traffic_signal")
find_access_tag = require("lib/access").find_access_tag
limit = require("lib/maxspeed").limit
Measure = require("lib/measure")

local BikeCommon = {}

-- smoothness values that mark genuinely rough ground: rideable on a gravel bike, but nothing like a
-- compacted or good-smoothness gravel road, so the gravel profile caps their speed at the end of
-- process_way. Plain "bad" is deliberately absent — that is a gravel bike's home turf. Kept in sync with
-- GravelWayTags.ROUGH_SMOOTHNESS on the Java side, which gates the gravel CSV's HG1 pin on the same set.
local ROUGH_SMOOTHNESS = Set {
  'very_bad',
  'horrible',
  'very_horrible',
  'impassable',
}

function BikeCommon.make_profile(cfg)
  local VERY_LOW_SPEED = cfg.very_low_speed
  local LOW_SPEED = cfg.low_speed
  local default_speed = cfg.default_speed

  -- Surface gate. The ONLY road-vs-gravel divergence introduced by this refactor:
  -- the original inline `is_road_surface` is replaced by the profile-supplied
  -- `cfg.is_allowed_surface`. For the road profile cfg.is_allowed_surface has the
  -- exact original body, so behavior is unchanged.
  local function is_road_surface(surface)
    return cfg.is_allowed_surface(surface)
  end

  -- A bridleway anyone has recorded as cyclable. gravel.lua bans bridleways outright
  -- (bicycle_speeds.bridleway = VERY_LOW_SPEED) because a German Reitweg is churned-up, narrow,
  -- horse-PRIORITY infrastructure. In England and Wales the same OSM tag means something else entirely: a
  -- public bridleway is a legal cycling right of way and the backbone of gravel riding there, and the ban
  -- was taking the whole network out — 2 030 km in a Chilterns bbox, ridden in only 38% of routing probes.
  --
  -- The two are told apart by whether a mapper recorded that bikes may use it, which is exactly the
  -- distinction and nothing more. Measured: 81.3% of Chilterns bridleway km carries
  -- bicycle=yes/designated/permissive or designation=public_bridleway/byway, against 16.6% in Saxony — so
  -- this opens Britain while leaving 83% of Saxony's bridleways (and the Leipzig way 114840900 the ban was
  -- calibrated on, horse=designated with no bicycle tag) exactly where they were.
  --
  -- A plain table rather than Set{}: this file is require()d from the profile's first line, before OSRM's
  -- lua globals are guaranteed to be in scope.
  local CYCLE_LEGAL_DESIGNATIONS = {
    public_bridleway = true,
    public_byway = true,
    restricted_byway = true,
    byway_open_to_all_traffic = true,
  }
  local function is_cycle_legal_bridleway(way, data)
    if data.highway ~= "bridleway" then
      return false
    end
    -- An explicit ban is the more specific statement and always wins. 6 Chilterns bridleways carry
    -- bicycle=no/private AND a cycle-legal designation; the access handlers should drop them anyway, but
    -- this rule must not be the one arguing for riding a way somebody said not to ride.
    if data.bicycle == "no" or data.bicycle == "private" or data.bicycle == "dismount" then
      return false
    end
    if data.bicycle == "yes" or data.bicycle == "designated" or data.bicycle == "permissive" then
      return true
    end
    return CYCLE_LEGAL_DESIGNATIONS[way:get_value_by_key("designation")] == true
  end

  -- Road: paving_stones is rated 10 km/h as a generic surface (rattly under a road bike), but a
  -- paving_stones CYCLE LANE is normal, well-laid cycle paving and rides far better than that. On
  -- dedicated cycle infrastructure (highway=cycleway, or bicycle=designated) give it the same x2 the
  -- cycleway branches give asphalt, i.e. 20 km/h -- still clearly below asphalt cycle infra (50), so a
  -- smooth parallel path still wins. Consulted at EVERY place surface_speeds is read for such a way:
  -- speed_handler clamps the surface speed in three separate spots and a later one would otherwise
  -- recompute the unboosted 10 straight back in. Gravel is untouched (its paving_stones handling is
  -- deliberately different -- see boost_cycle_surface).
  --
  -- segregated=no excluded: "dedicated cycle infrastructure" is exactly what such a way is NOT. It is a
  -- shared-use promenade/towpath where pedestrians have equal run of the surface, so a road bike cannot
  -- hold the speed the boost assumes -- you are weaving through people on foot. Boosting it doubled the
  -- Putney Thames Path (ways 3677792 / 1485123650, highway=cycleway + foot=designated + segregated=no +
  -- surface=paving_stones) from 20 to 40 km/h, which made a 433 m towpath shortcut beat the 498 m road
  -- line in OsrmRoutingUKTest. The x2 cycleway multiplier still applies to it (10 -> 20) as it always
  -- did; only this surface boost, which is scoped to genuine cycle infrastructure, is withheld.
  local function surface_speed_for(profile, data, surf)
    local sp = profile.surface_speeds[surf]
    if sp and cfg.profile == "road" and surf == "paving_stones"
        and data.segregated ~= "no"
        and (data.highway == "cycleway" or data.bicycle == "designated") then
      return sp * 2
    end
    return sp
  end

  -- Paved / firm surface family (asphalt-grade). Used to gate the bicycle=designated footway/path speed
  -- boost on the gravel profile ("not unpaved" = a paved or untagged surface).
  local paved_surfaces = Set {
    'asphalt', 'paved', 'concrete', 'concrete:plates', 'concrete:lanes', 'tarmac', 'sealed', 'paving_stones'
  }

  -- Off-road highway classes that are usually unpaved when no surface is tagged (cycle-network boost in
  -- process_way): the road profile lifts one of these only with an explicit road surface, gravel lifts a bare one.
  local unsurfaced_by_default = Set {
    'track', 'path', 'footway', 'bridleway', 'pedestrian'
  }

  -- Whether a cycle way/path (bicycle=designated footway/path, or a cycleway/designated lane) qualifies
  -- for the cycleway-like speed boost. The surface gate is the only per-profile difference, kept here so
  -- the boost branches themselves stay shared (not copied):
  --   road   -> boost genuinely PAVED paths (is_road_surface) — road bikes prefer smooth cycle infra.
  --   gravel -> boost UNPAVED paths; a NO-surface cycleway/designated path counts as unpaved too (assume
  --             not paved — a bare cycleway/Radweg is dedicated cycle infra a gravel bike rides gladly, so
  --             it should not collapse to the plain paved-connector speed). Only an EXPLICITLY paved
  --             surface stays a connector (no boost).
  local function boost_cycle_surface(surface)
    if cfg.profile == "gravel" then
      return surface == nil or not paved_surfaces[surface]
    end
    return is_road_surface(surface)
  end

  -- GRAVEL ONLY: ride an unpaved way still tagged highway=construction when its last on-the-ground survey
  -- (check_date) is at least ~3 months old. A construction way is normally dropped entirely (WayHandlers.
  -- blocked_ways), but a compacted/gravel path surveyed a quarter-year ago as "construction" is almost
  -- always finished by now (check_date is always a PAST date -- when a mapper last verified the tags --
  -- so we require it to be old, not merely present). Gated to gravel + explicitly unpaved surface so a
  -- genuinely torn-up paved road, or a freshly-surveyed one, stays blocked. The graph's "today" is its
  -- build date (os.time at extract), so rebuilding re-evaluates staleness.
  local CONSTRUCTION_MIN_AGE_DAYS = 90   -- ~3 months
  local function construction_ride_allowed(way, data)
    if cfg.profile ~= "gravel" then return false end
    if data.highway ~= "construction" then return false end
    -- unpaved only: needs an explicit non-paved surface (compacted/gravel/ground/...); bare or paved stays blocked
    if not data.surface or paved_surfaces[data.surface] then return false end
    local cd = way:get_value_by_key("check_date")
    if not cd then return false end
    local y, mo, d = cd:match("^(%d%d%d%d)%-(%d%d?)%-(%d%d?)")
    if not y then return false end   -- require full YYYY-MM-DD; partial/garbage dates stay blocked
    local surveyed = os.time({ year = tonumber(y), month = tonumber(mo), day = tonumber(d), hour = 12 })
    if not surveyed then return false end
    return (os.time() - surveyed) / 86400.0 >= CONSTRUCTION_MIN_AGE_DAYS
  end

  -- Whether a turn leg's speed counts as a full-speed ("fast") road.
  --
  -- In process_turn, turn.source_speed/target_speed is NOT the speed the profile
  -- assigned. OSRM reconstructs it from the stored edge as
  -- int(36 * distance_meters / duration_deciseconds) (see ExtractionTurnLeg in
  -- osrm-backend/include/extractor/extraction_turn.hpp). Both the stored duration
  -- (integer deciseconds) and the final int() truncation are lossy, so a road set
  -- to default_speed (25) reads back as 24 here. Comparing with == default_speed
  -- would therefore reject ordinary full-speed roads, so we allow a 10% tolerance.
  local function is_fast_road(speed, profile)
    return speed >= profile.default_speed * 0.9
  end

  local function isBridgePassable(data)
    if not data.bridge then
      return false
    end

    if data["disused:bridge"] == "yes" or data["abandoned:bridge"] == "yes" then
      return false
    end

    if data.construction or data["bridge:construction"] then
      return false
    end

    if data.access == "no" or data.access == "private" then
      return false
    end

    if data.bicycle == "no" or data.bicycle == "dismount" then
      return false
    end

    if data.bridge == "low_water_crossing" then
      return true
    end

    if data.bridge == "movable" then
      return true
    end

    return data.bridge == "yes" or data.bridge == "aqueduct" or data.bridge == "boardwalk" or
           data.bridge == "cantilever" or data.bridge == "covered" or data.bridge == "trestle" or
           data.bridge == "viaduct"
  end

  local function isRoadBicycleAllowed(profile, data)
    local bicycle = data.bicycle
    local bicycle_road = data.bicycle_road
    local cyclestreet = data.cyclestreet
    local cycleway = data.cycleway
    local cycleway_left = data.cycleway_left
    local cycleway_right = data.cycleway_right

    local allowed_bicycle_tags = {
      "yes",
      "designated",
      "lane",
      "track",
      "shared_lane",
      "share_busway",
      "shoulder",
      "separate",
      "opposite"
    }

    if bicycle then
      for _, tag in ipairs(allowed_bicycle_tags) do
        if bicycle == tag then
          return true
        end
      end
    end

    if bicycle_road == "yes" then
      return true
    end

    if cyclestreet == "yes" then
      return true
    end

    if cycleway and profile.cycleway_tags[cycleway] then
      return true
    end

    if cycleway_left and profile.cycleway_tags[cycleway_left] then
      return true
    end

    if cycleway_right and profile.cycleway_tags[cycleway_right] then
      return true
    end

    return false
  end

  local function setup()
    local default_speed = cfg.default_speed
    local walking_speed = LOW_SPEED

    mode = {
        inaccessible = 0,
        cycling = 1,
        pushing_bike = 2,
        ferry = 3,
        train = 4,
        highway_cycling = 5,
      }

    return {
      properties = {
        u_turn_penalty                = 1000,
        -- Gravel bumps this to 20 (paired with the gravel-only signalized-crossing detection above) so
        -- crossing-dense corridors are discouraged; road keeps its original 10 -- the UK distance tests are
        -- calibrated to it and it must stay unchanged.
        traffic_light_penalty         = (cfg.profile == "gravel") and 60 or 10,
  --       traffic_light_penalty         = 30,
        --weight_name                   = 'cyclability',
        weight_name                   = 'duration',
        process_call_tagless_node     = false,
        max_speed_for_map_matching    = 110/3.6, -- kmph -> m/s
        use_turn_restrictions         = false,
        continue_straight_at_waypoint = false,
        mode_change_penalty           = 30,
        use_relations                 = true,
        left_hand_driving             = false, -- default for most countries
      },

      default_mode              = mode.cycling,
      default_speed             = default_speed,
      walking_speed             = walking_speed,
      oneway_handling           = true,
      turn_penalty              = 100,
      --turn_bias                 = 2.0, -- right turns are more cheaper than left turns
      turn_bias                 = 1.0,
      use_public_transport      = false,

      -- Exclude narrow ways, in particular to route with cargo bike
      width                     = nil, -- Cargo bike could 0.5 width, in meters
      exclude_cargo_bike        = false,

      allowed_start_modes = Set {
        mode.cycling,
        mode.pushing_bike,
        mode.highway_cycling
      },

      barrier_blacklist = Set {
        'yes',
        'wall',
        'fence'
      },

      access_tag_whitelist = Set {
        'yes',
        'permissive',
        'designated'
      },

      access_tag_blacklist = Set {
        'no',
        'private',
        -- 'agricultural' and 'forestry' are PURPOSE restrictions on motor/farm/logging traffic, NOT a
        -- "keep out" like no/private. The farm- and forest-access tracks they mark are open to bicycles
        -- under right-to-roam (e.g. Germany/Saxony forest roads) and are exactly the gravel these rides
        -- use. Shared by road + gravel (bike_common); an explicit bicycle=no/private still blocks because
        -- the access hierarchy (bicycle > vehicle > access) is checked first. e.g. OSM way 794555859
        -- (highway=track surface=compacted access=forestry, Leipzig) is now rideable.
        'delivery',
        -- When a way is tagged with `use_sidepath` a parallel way suitable for
        -- cyclists is mapped and must be used instead (by law). This tag is
        -- used on ways that normally may be used by cyclists, but not when
        -- a signposted parallel cycleway is available. For purposes of routing
        -- cyclists, this value should be treated as 'no access for bicycles'.
        'use_sidepath',
        'hiking',
        'trail',
        'foot',
        'pedestrian'
      },

      restricted_access_tag_list = Set { },

      restricted_highway_whitelist = Set { },

      -- tags disallow access to in combination with highway=service
      service_access_tag_blacklist = Set { },

      construction_whitelist = Set {
        'no',
        'widening',
        'minor',
      },

      access_tags_hierarchy = Sequence {
        'bicycle',
        'vehicle',
        'access'
      },

      restrictions = Set {
        'bicycle'
      },

      cycleway_tags = Set {
        'lane',
        'shared_lane',
        'share_busway',
        'track',
        'separate',
        'crossing',
        'shoulder',
        'link',
        'traffic_island',
        'asl',
        'opposite',
        'opposite_lane',
        'opposite_share_busway',
        'opposite_track',
        'shared',
        'exclusive',
        'advisory',
      },

      opposite_cycleway_tags = Set {
        'opposite',
        'opposite_lane',
        'opposite_track',
        'opposite_share_busway'
      },

      -- Cycle infrastructure that, when tagged on BOTH sides of a one-way road, in practice means a
      -- contraflow lane: one of the two sides runs against the traffic direction. A deliberate
      -- subset of cycleway_tags -- 'separate' means the infrastructure is a parallel way (so this
      -- road carries none) and 'crossing'/'link'/'traffic_island' are not riding infrastructure.
      contraflow_cycleway_tags = Set {
        'lane',
        'track',
        'share_busway',
      },

      -- Cycleway tag values that mark a road as "bike-friendly with cars":
      -- dedicated lane, track, or shared bus lane on a regular road.
      -- Excludes shared_lane (just paint), separate (different way), and situational tags.
      turn_friendly_cycleway_tags = Set {
        'lane',
        'track',
        'share_busway',
        'opposite_lane',
        'opposite_track',
        'opposite_share_busway',
      },

      cycleway_relation_types = Set {
        'route',
        'network'
      },

      cycleway_route_types = Set {
        'bicycle',
        'bike'
      },

      cycleway_network_types = Set {
        'lcn',  -- local cycling network
        'rcn',  -- regional cycling network
        'ncn',  -- national cycling network
        'icn'   -- international cycling network
      },

      relation_types = Sequence {
        "route",        -- Individual cycling routes
        "route_master", -- Groups of related cycling routes
        "network"       -- Bicycle networks
      },

      -- reduce the driving speed by 30% for unsafe roads
      -- only used for cyclability metric
      unsafe_highway_list = {
        primary = 0.5,
        trunk = 0.5,
        secondary = 0.65,
        tertiary = 0.8,
        primary_link = 0.5,
        secondary_link = 0.65,
        tertiary_link = 0.8,
      },

      service_penalties = {
        alley             = 0.5,
      },

      bicycle_speeds = cfg.bicycle_speeds,

      pedestrian_speeds = {
        footway = walking_speed,
        pedestrian = walking_speed,
        -- steps (stairs) must stay near-impassable for a road bike: keep 0.5 km/h, NOT LOW_SPEED(3),
        -- otherwise the lowered turn penalty lets routes shortcut over stairs (e.g. UK Putney 3759m).
        steps = VERY_LOW_SPEED -- https://www.openstreetmap.org/way/25838958
      },

      railway_speeds = {
        train = 0,
        railway = 0,
        subway = 0,
        light_rail = 0,
        monorail = 0,
        tram = 0
      },

      platform_speeds = {
        platform = 0;
      },

      amenity_speeds = {
        parking = 10,
        parking_entrance = 10
      },

      man_made_speeds = {
        pier = walking_speed
      },

      route_speeds = {
        ferry = 0.5
      },

      surface_speeds = cfg.surface_speeds,

      classes = Sequence {
          'ferry', 'tunnel'
      },

      -- Which classes should be excludable
      -- This increases memory usage so its disabled by default.
      excludable = Sequence {
  --        Set {'ferry'}
      },

      tracktype_speeds = cfg.tracktype_speeds,

      smoothness_speeds = cfg.smoothness_speeds,

      avoid = cfg.avoid
    }
  end

  local function process_node(profile, node, result)
    -- parse access and barrier tags
    local highway = node:get_value_by_key("highway")
    local is_crossing = highway and highway == "crossing"

    local access = find_access_tag(node, profile.access_tags_hierarchy)
    local barrier = node:get_value_by_key("barrier")
    -- A lift_gate (liftable boom/vehicle gate, e.g. a park/forest access barrier) tagged access=no
    -- restricts MOTOR traffic; bikes and pedestrians pass it (these are typically foot=yes). Treat
    -- lift_gate + access=no as legal for bikes on BOTH road and gravel so OSRM does not hard-block the
    -- passage -- e.g. OSM nodes 2758568369 / 2758568400 (Leipzig). Without this the access=no below
    -- would barrier the node and force a long detour around the gate.
    local is_passable_lift_gate = (barrier == "lift_gate" and access == "no")
    if access and access ~= "" then
      -- access restrictions on crossing nodes are not relevant for
      -- the traffic on the road
      if profile.access_tag_blacklist[access] and not is_crossing and not is_passable_lift_gate then
        result.barrier = true
      end
    else
      if barrier and "" ~= barrier then
        if profile.barrier_blacklist[barrier] then
          result.barrier = true
        end
      end
    end

    if profile.exclude_cargo_bike then
      local cargo_bike = node:get_value_by_key("cargo_bike")
      if cargo_bike and cargo_bike == "no" then
        result.barrier = true
      end
    end

    -- width
    if profile.width then
      -- From barrier=cycle_barrier or other barriers
      local maxwidth_physical = node:get_value_by_key("maxwidth:physical")
      local maxwidth_physical_meter = maxwidth_physical and Measure.parse_value_meters(maxwidth_physical) or 99
      local opening = node:get_value_by_key("opening")
      local opening_meter = opening and Measure.parse_value_meters(opening) or 99
      local width_meter = math.min(maxwidth_physical_meter, opening_meter)

      if width_meter and width_meter < profile.width then
        result.barrier = true
      end
    end

    -- check if node is a traffic light
    local is_signal = TrafficSignal.get_value(node)
    -- Signalized pedestrian/bicycle crossings use modern tagging: the node is
    -- highway=crossing with crossing=traffic_signals (or crossing:signals=yes),
    -- NOT highway=traffic_signals, so TrafficSignal.get_value misses them and they
    -- cost nothing. A cyclist still waits at the red, so a big-road corridor with
    -- many such crossings was undercounted and routes freely zig-zagged across
    -- major roads. Treat a signalized crossing like a traffic light so the route
    -- prefers corridors with fewer of them. GRAVEL ONLY -- the heavily-tuned road
    -- profile has many UK distance tests calibrated to the old (no-crossing-penalty)
    -- behaviour, so keep it byte-for-byte unchanged there.
    -- (result.traffic_lights is a write-only sol property, so build the value in a
    -- local and assign once.)
    if cfg.profile == "gravel" and not is_signal and is_crossing then
      local crossing = node:get_value_by_key("crossing")
      local crossing_signals = node:get_value_by_key("crossing:signals")
      if crossing == "traffic_signals" or crossing_signals == "yes" then
        is_signal = true
      end
    end
    result.traffic_lights = is_signal
  end

  -- Country-specific speed limits from https://wiki.openstreetmap.org/wiki/Key:maxspeed
  -- Format: country_speeds["CC:zone"] = speed_in_kmh
  local country_speeds = {
      -- Argentina
      ["AR:urban"] = 40,
      ["AR:rural"] = 110,
      ["AR:motorway"] = 130,
      -- Austria
      ["AT:urban"] = 50,
      ["AT:rural"] = 100,
      ["AT:motorway"] = 130,
      ["AT:bicycle_road"] = 30,
      -- Belarus
      ["BY:urban"] = 60,
      ["BY:rural"] = 90,
      ["BY:motorway"] = 110,
      ["BY:living_street"] = 20,
      -- Belgium
      ["BE:urban"] = 50,
      ["BE:rural"] = 70,
      ["BE:motorway"] = 120,
      ["BE:zone30"] = 30,
      -- Bulgaria
      ["BG:urban"] = 50,
      ["BG:rural"] = 90,
      ["BG:motorway"] = 140,
      ["BG:living_street"] = 20,
      -- Czech Republic
      ["CZ:urban"] = 50,
      ["CZ:rural"] = 90,
      ["CZ:motorway"] = 130,
      ["CZ:living_street"] = 20,
      ["CZ:trunk"] = 110,
      -- Denmark
      ["DK:urban"] = 50,
      ["DK:rural"] = 80,
      ["DK:motorway"] = 130,
      -- Estonia
      ["EE:urban"] = 50,
      ["EE:rural"] = 90,
      -- Finland
      ["FI:urban"] = 50,
      ["FI:rural"] = 80,
      -- France
      ["FR:urban"] = 50,
      ["FR:rural"] = 80,
      ["FR:motorway"] = 130,
      ["FR:zone30"] = 30,
      -- Germany (none = no limit, we use 150 as practical limit)
      ["DE:urban"] = 50,
      ["DE:rural"] = 100,
      ["DE:motorway"] = 150,
      ["DE:living_street"] = 7,
      ["DE:zone30"] = 30,
      ["DE:zone20"] = 20,
      ["DE:bicycle_road"] = 30,
      -- Great Britain (stored in km/h, original is mph)
      ["GB:urban"] = 48,      -- 30 mph
      ["GB:rural"] = 97,      -- 60 mph
      ["GB:motorway"] = 113,  -- 70 mph
      ["GB:nsl_single"] = 97, -- 60 mph national speed limit single carriageway
      ["GB:nsl_dual"] = 113,  -- 70 mph national speed limit dual carriageway
      -- Greece
      ["GR:urban"] = 50,
      ["GR:rural"] = 90,
      ["GR:motorway"] = 130,
      ["GR:living_street"] = 20,
      -- Hungary
      ["HU:urban"] = 50,
      ["HU:rural"] = 90,
      ["HU:motorway"] = 130,
      ["HU:living_street"] = 20,
      ["HU:trunk"] = 110,
      -- Israel
      ["IL:urban"] = 50,
      ["IL:rural"] = 80,
      ["IL:motorway"] = 110,
      ["IL:living_street"] = 30,
      -- India
      ["IN:urban"] = 70,
      ["IN:rural"] = 70,
      ["IN:motorway"] = 120,
      -- Indonesia
      ["ID:urban"] = 50,
      ["ID:rural"] = 80,
      ["ID:motorway"] = 100,
      ["ID:residential"] = 30,
      -- Italy
      ["IT:urban"] = 50,
      ["IT:rural"] = 90,
      ["IT:motorway"] = 130,
      ["IT:trunk"] = 110,
      -- Japan
      ["JP:rural"] = 60,
      ["JP:motorway"] = 100,
      ["JP:nsl"] = 60,
      -- South Korea
      ["KR:urban"] = 50,
      ["KR:rural"] = 60,
      ["KR:motorway"] = 80,
      ["KR:trunk"] = 80,
      -- Latvia
      ["LV:urban"] = 50,
      ["LV:rural"] = 90,
      -- Lithuania
      ["LT:urban"] = 50,
      ["LT:rural"] = 90,
      ["LT:motorway"] = 130,
      -- Netherlands
      ["NL:urban"] = 50,
      ["NL:rural"] = 80,
      ["NL:motorway"] = 130,
      ["NL:living_street"] = 15,
      ["NL:zone30"] = 30,
      -- Norway
      ["NO:urban"] = 50,
      ["NO:rural"] = 80,
      -- Philippines
      ["PH:urban"] = 40,
      ["PH:rural"] = 80,
      ["PH:motorway"] = 100,
      -- Poland
      ["PL:urban"] = 50,
      ["PL:rural"] = 90,
      ["PL:motorway"] = 140,
      ["PL:trunk"] = 120,
      ["PL:living_street"] = 20,
      ["PL:zone30"] = 30,
      -- Portugal
      ["PT:urban"] = 50,
      ["PT:rural"] = 90,
      ["PT:motorway"] = 120,
      ["PT:trunk"] = 100,
      -- Romania
      ["RO:urban"] = 50,
      ["RO:rural"] = 90,
      ["RO:motorway"] = 130,
      ["RO:trunk"] = 100,
      -- Russia
      ["RU:urban"] = 60,
      ["RU:rural"] = 90,
      ["RU:motorway"] = 110,
      ["RU:living_street"] = 20,
      -- Serbia
      ["RS:urban"] = 50,
      ["RS:rural"] = 80,
      ["RS:motorway"] = 130,
      ["RS:trunk"] = 100,
      -- Slovakia
      ["SK:urban"] = 50,
      ["SK:rural"] = 90,
      ["SK:motorway"] = 130,
      ["SK:living_street"] = 20,
      ["SK:trunk"] = 130,
      -- Slovenia
      ["SI:urban"] = 50,
      ["SI:rural"] = 90,
      ["SI:motorway"] = 130,
      ["SI:trunk"] = 110,
      -- South Africa
      ["ZA:urban"] = 60,
      ["ZA:rural"] = 100,
      ["ZA:motorway"] = 120,
      -- Spain
      ["ES:urban"] = 50,
      ["ES:rural"] = 90,
      ["ES:motorway"] = 120,
      ["ES:living_street"] = 20,
      ["ES:zone30"] = 30,
      ["ES:trunk"] = 100,
      -- Sweden
      ["SE:urban"] = 50,
      ["SE:rural"] = 70,
      -- Switzerland
      ["CH:urban"] = 50,
      ["CH:rural"] = 80,
      ["CH:motorway"] = 120,
      ["CH:trunk"] = 100,
      -- Turkey
      ["TR:urban"] = 50,
      ["TR:rural"] = 90,
      ["TR:motorway"] = 120,
      ["TR:living_street"] = 20,
      -- Ukraine
      ["UA:urban"] = 50,
      ["UA:rural"] = 90,
      ["UA:motorway"] = 130,
      ["UA:living_street"] = 20,
      -- Uzbekistan
      ["UZ:urban"] = 70,
      ["UZ:rural"] = 100,
      ["UZ:motorway"] = 110,
      ["UZ:living_street"] = 30,
  }

  local function parse_maxspeed(way)
      local max_speed = way:get_value_by_key("maxspeed")
      local max_speed_type = way:get_value_by_key("maxspeed:type")

      -- Try maxspeed tag first, then maxspeed:type
      local speed_value = max_speed or max_speed_type
      if not speed_value then
          return 0
      end

      -- Handle "none" (e.g., German autobahn advisory speed)
      if speed_value == "none" then
          return 150
      end

      -- Handle "walk" or "walking" (living streets)
      if speed_value == "walk" or speed_value == "walking" then
          return 6
      end

      -- Handle country:zone format (e.g., "DE:urban", "RU:motorway")
      local country_zone = string.upper(speed_value)
      if country_speeds[country_zone] then
          return country_speeds[country_zone]
      end

      -- Handle numeric values with optional units
      local num, unit = string.match(speed_value, "^(%d+)%s*(%a*)$")
      if num then
          local speed = tonumber(num)
          if unit == "mph" then
              return math.floor(speed * 1.609344 + 0.5)
          elseif unit == "knots" then
              return math.floor(speed * 1.852 + 0.5)
          else
              -- Default is km/h
              return speed
          end
      end

      -- Fallback to OSRM's built-in parser
      return Measure.get_max_speed(max_speed) or 0
  end

  local function speed_handler(profile,way,result,data)
    if (data.highway == "motorway" or data.highway == "motorway_link") then
      result.forward_speed = 0
      result.backward_speed = 0
      return;
    end
    if way:get_value_by_key("seasonal") == "yes" then
      result.forward_speed = 0
      result.backward_speed = 0
      return
    end
    -- A ferry is the only way across some straits (Bosphorus, Dardanelles: every road crossing there is a motorway),
    -- so banning it sent San Marino -> Kayseri (route 10546455) 6229 km around the Black Sea. It rides at
    -- route_speeds.ferry, far below riding speed, so OSRM takes one only when the land detour is long, and the
    -- backend charges every ferry in the route score (ScoreManager.ferryPenalty). The tagged duration is ignored:
    -- a real ferry beats riding, which would make ferries attractive. bicycle=no ferries are already dropped by the
    -- access check in handle_bicycle_tags.
    if (data.route == "ferry") then
      result.forward_mode = mode.ferry
      result.backward_mode = mode.ferry
      result.forward_speed = profile.route_speeds.ferry
      result.backward_speed = profile.route_speeds.ferry
      return;
    end
    data.way_type_allows_pushing = false
    --DEBUG: if way:id() == 442985813 then
    -- speed

    local tracktype = data.tracktype
    local lanes = data.lanes and tonumber(data.lanes) or 0

    local surface = data.surface
    -- No guess here for a way without a surface: ModifyOsmWays wrote every surface AutoRoute knows
    -- (OSMGraphMapper.surfaceForGraph), and the compact tiles call the rest unpaved.

    -- Check for NHS (major highways), HGV (truck traffic), and expressway tags
    local nhs = way:get_value_by_key("NHS")
    local hgv = way:get_value_by_key("hgv")
    local expressway = way:get_value_by_key("expressway")

    local speed = profile.bicycle_speeds[data.highway] or 0
    -- Gravel: a track/path carrying an explicit tracktype grade is a real farm/forest doubletrack (e.g. an
    -- asphalt grade1 field road, OSM way 95239327), NOT a mere paved connector. Ride it at paved_track_speed
    -- (20) instead of clamping to the ~10 km/h asphalt-connector speed -- a pleasant, good connector. But a
    -- paved track is still WORSE for a gravel bike than a real unpaved gravel road, so it stays clearly below
    -- GRAVEL_SPEED (30): otherwise it ties the parallel gravel and the shorter asphalt line wins (Leipzig
    -- Oberer/Unterer Uferweg, Pflaumenallee). Only track/path (not roads), only when a tracktype grade is
    -- present. Guarded below so the path->default_speed reset and the surface clamp don't undo it.
    local is_gravel_paved_track = cfg.profile == "gravel"
        and (data.highway == "track" or data.highway == "path")
        and tracktype and profile.tracktype_speeds[tracktype]
        and surface and paved_surfaces[surface]
    if tracktype and profile.tracktype_speeds[tracktype] then -- https://www.openstreetmap.org/way/25317803
        local good_surface = surface ~= nil and is_road_surface(surface)
        local good_smoothness = data.smoothness == "excellent" or data.smoothness == "good"
        if is_gravel_paved_track then
          -- A paved track/path is a good connector but WORSE for a gravel bike than a real unpaved gravel
          -- road, so ride it at paved_track_speed (20), clearly below GRAVEL_SPEED (30) — otherwise it ties
          -- the parallel gravel and the shorter asphalt line wins (Leipzig Oberer/Unterer Uferweg,
          -- Pflaumenallee). Still well above the ~10 asphalt-connector base, so it stays pleasant to ride.
          -- min() keeps a rare paved grade5 at its slower tracktype speed (11).
          speed = math.min(cfg.paved_track_speed or profile.tracktype_speeds[tracktype],
                           profile.tracktype_speeds[tracktype])
        elseif good_surface then
          -- surface speed; an allowed-but-unlisted surface (gravel profile's permissive
          -- is_allowed_surface) falls back to default_speed. Explicit 0 entries are preserved.
          -- For the road profile every allowed surface is present in surface_speeds, so this
          -- is a no-op there (behavior unchanged).
          local surface_speed = profile.surface_speeds[surface]
          if surface_speed == nil then surface_speed = profile.default_speed end
          -- grade1 with good surface is fine, use surface speed directly
          if tracktype == "grade1" then
            speed = surface_speed
          elseif data.highway ~= "track" or good_smoothness then
            -- https://www.openstreetmap.org/way/489589483 (asphalt cycleway mistagged grade3 - tracktype only penalizes real tracks)
            -- https://www.openstreetmap.org/way/222035412 (asphalt cycleway with smoothness=excellent - trust explicit smoothness)
            speed = surface_speed
          else
            -- https://www.openstreetmap.org/way/153756722 (concrete:lanes but grade2 - take the worse)
            speed = math.min(surface_speed, profile.tracktype_speeds[tracktype])
          end
        elseif data.highway ~= "track" and good_smoothness then
          -- no surface tag but explicit good smoothness on a non-track way - keep the highway speed
        else
          speed = profile.tracktype_speeds[tracktype]
        end
    end
    if (data.highway == "path" and is_road_surface(surface)) and not is_gravel_paved_track then -- https://www.openstreetmap.org/way/1163443297
      speed = profile.default_speed
    end
    -- it always decrease cycleway speeds (but a gravel paved track/path with a tracktype keeps its
    -- tracktype speed -- the surface clamp would otherwise drag it back to the paved connector speed)
    local clamp_surface_speed = surface and surface_speed_for(profile, data, surface)
    if (surface and clamp_surface_speed and clamp_surface_speed < speed)
        and not is_gravel_paved_track then
      speed = clamp_surface_speed
    end
    -- Gravel: a known gravel-preferred surface SETS the speed (promotes up), not just caps it.
    -- The block above only promotes surface speed INSIDE the tracktype branch, so a gravel road
    -- WITHOUT a tracktype tag (very common) keeps the paved-highway base and ties asphalt — then a
    -- shortest-path router takes the asphalt. Promoting here makes a tagged gravel/dirt/unpaved
    -- surface ride at GRAVEL_SPEED so it beats asphalt. Skipped for a track WITH a tracktype, where
    -- the tracktype branch already balanced surface vs grade (e.g. a grade5 track stays slow); the
    -- mtb:scale and smoothness penalties below run after this and still win.
    if cfg.profile == "gravel" and surface and not (data.highway == "track" and tracktype)
        -- Don't promote high-traffic paved through-roads: a primary/trunk tagged asphalt would be
        -- restored to default_speed, defeating the LOW_SPEED base (gravel.lua) that keeps gravel off
        -- them. They then fall through to the bicycle_speeds[highway] branch and keep LOW_SPEED.
        and not (data.highway == "primary" or data.highway == "trunk"
                 or data.highway == "primary_link" or data.highway == "trunk_link")
        -- Don't promote a pedestrian-PRIORITY path (foot=designated) where bikes are merely tolerated
        -- (bicycle ~= "designated"). These are shared paths where pedestrians own the space (e.g.
        -- foot=designated, segregated=no, surface=paving_stones -> way 713030452): promoting the paved
        -- surface to 15 made line 791 output 15, so gravel routes rode a footpath instead of a road. Keeping
        -- the LOW_SPEED base makes it a last-resort connector.
        -- NOTE: the foot=designated gate is deliberate. A plain footway/path (surface=paving_stones, no
        -- foot=designated) is a normal connector that recorded gravel rides genuinely use — e.g. the
        -- Petrovaradin-fortress footways in the Serbia coverage rides. De-promoting ALL footways forced
        -- 5-6 km detours around them (GravelRoutesOsrmCoverage*Test), so only the pedestrian-priority ones
        -- are held down here. A footway/path tagged bicycle=designated is real cycle infra, handled separately.
        and not ((data.highway == "footway" or data.highway == "pedestrian" or data.highway == "steps")
                 and data.foot == "designated" and data.bicycle ~= "designated")
        -- Don't promote a bridleway. gravel.lua deliberately sets bicycle_speeds.bridleway =
        -- VERY_LOW_SPEED (horse tracks are churned-up, soft and narrow — often width=1 — and are
        -- horse-priority infra, not gravel-bike terrain), but virtually every bridleway also carries an
        -- unpaved surface tag, so this promotion restored it to full GRAVEL_SPEED and made it one of the
        -- FASTEST ways in the graph. That left the VERY_LOW_SPEED entry dead except on the rare paved or
        -- untagged bridleway. e.g. Leipzig way 114840900 (bridleway horse=designated surface=ground
        -- width=1) rode at 40-45 km/h and beat the parallel fine_gravel track 60101136 ~48 m away.
        -- Without the gate a bridleway keeps its VERY_LOW_SPEED base, matching the already-correct
        -- surface=mud bridleway 86715121 (~0.4 km/h) -> LeipzigRoutesTest.testHorseRoads.
        -- ...unless the bridleway is one anyone may legally cycle (see is_cycle_legal_bridleway): there the
        -- surface tag is describing gravel-bike terrain, not a horse track, and withholding the promotion
        -- was pricing 1 651 km of Chilterns right-of-way at 0.5 km/h.
        and (data.highway ~= "bridleway" or is_cycle_legal_bridleway(way, data))
        -- Only PREFERRED (unpaved) surfaces promote. A paved surface (asphalt/concrete/paving_stones =
        -- default_speed) must never RAISE a deliberately-lowered highway base (e.g. tertiary =
        -- default_speed/3): gravel takes the MIN of base and paved-surface speed there, so a discouraged
        -- asphalt through-road stays slow and quieter streets win. Preferred surfaces (> default_speed)
        -- still promote so surface=gravel/dirt beats asphalt.
        and profile.surface_speeds[surface] and profile.surface_speeds[surface] > speed
        and profile.surface_speeds[surface] > profile.default_speed then
      speed = profile.surface_speeds[surface]
    end
    if data.mtb_scale and tonumber(data.mtb_scale) then
      local mtb = tonumber(data.mtb_scale)
      if cfg.profile == "gravel" then
        -- gravel bikes ride easy MTB tracks (mtb:scale 0-1); penalize 2; avoid 3+
        if mtb >= 3 then
          speed = 0
        elseif mtb >= 2 then
          speed = math.min(speed, LOW_SPEED)
        end
      elseif mtb >= 0 then
        --  https://www.openstreetmap.org/way/87329570 paved but mtb_scace=1 - be pessimistic (road)
        speed = 0
      end
    end

    if data.highway == "primary" or data.highway == "trunk" then
      result.forward_mode = mode.highway_cycling
      result.backward_mode = mode.highway_cycling
    end

    if (data.highway == "primary" or data.highway == "trunk") and (data.oneway == "yes" and lanes >= 2 and data.maxspeed > 80) then
      -- setup LOW_SPEED for all primary & trunk?
      result.forward_speed = 1
      result.backward_speed = 1
      result.forward_mode = mode.highway_cycling
      result.backward_mode = mode.highway_cycling
    elseif (data.highway == "tertiary" or data.highway == "secondary") and (lanes >= 2 and data.maxspeed >= 100 and speed == profile.default_speed) then
      -- # validate on 31399133 & 143101601
      --https://www.openstreetmap.org/way/124997720
      local lowerSpeed = 5
      result.forward_speed = lowerSpeed
      result.backward_speed = lowerSpeed
    elseif expressway == "yes" then
      -- Avoid expressways (high-speed roads similar to highways)
      result.forward_speed = LOW_SPEED  -- Practically avoid
      result.backward_speed = LOW_SPEED
      result.forward_mode = mode.highway_cycling
      result.backward_mode = mode.highway_cycling
    elseif nhs and (nhs == "yes" or nhs == "Interstate" or nhs == "STRAHNET") then
      -- Avoid NHS highways (major national highways with heavy traffic)
      result.forward_speed = LOW_SPEED  -- Practically avoid
      result.backward_speed = LOW_SPEED
      result.forward_mode = mode.highway_cycling
      result.backward_mode = mode.highway_cycling
    elseif hgv == "designated" then
      -- Heavily penalize designated truck routes
      result.forward_speed = 1
      result.backward_speed = 1
      result.forward_mode = mode.highway_cycling
      result.backward_mode = mode.highway_cycling
    elseif (speed >= profile.default_speed) and isRoadBicycleAllowed(profile, data) and (is_road_surface(surface) or is_road_surface(data.cycleway_surface)) then
      -- Road bikes love (paved) cycleways -> x2. Gravel bikes prefer UNPAVED cycle infra: an unpaved
      -- cycleway/designated lane is a dedicated gravel path we boost x2, while a paved one keeps its base
      -- speed (mult 1) as a plain city connector -- symmetric with the designated footway/path branch and
      -- gated by the shared boost_cycle_surface() (road->paved, gravel->unpaved).
      local cycleWayMultiplicator = cfg.cycleway_multiplier or 2
      if cfg.profile == "gravel" then
        cycleWayMultiplicator = boost_cycle_surface(surface) and 2 or (cfg.cycleway_multiplier or 1)
      end
      if (data.highway == "cycleway" or data.bicycle == "designated") then --https://www.openstreetmap.org/way/1052708536
        result.forward_speed = speed * cycleWayMultiplicator
        result.backward_speed = speed * cycleWayMultiplicator
        -- Dedicated cycle infrastructure is walkable, so a direction closed by oneway:bicycle=yes/-1 must
        -- stay reachable on foot (bike_push_handler -> mode.pushing_bike at walking_speed). Every sibling
        -- speed branch sets this flag; this one did not, and the omission is only visible on a way FAST
        -- enough to reach this branch: the same segregated sidepath chain along Prager Straße (Leipzig) is
        -- pushable where it is surface=paving_stones (10 km/h -> falls through to the designated
        -- footway/path branch below, which sets the flag) and a hard wall where it is surface=asphalt
        -- (25 -> x2 = 50 km/h -> lands here). A destination on the asphalt half then cost a ~1000 m loop
        -- down Prager Straße and back instead of pushing the last ~40 m (ways 331359824 / 826279026 /
        -- 826279027, oneway:bicycle=yes). Backward pushing stays gated on `oneway` being absent inside
        -- bike_push_handler, so a plain oneway=yes street is NOT opened up by this.
        data.way_type_allows_pushing = true
      elseif (data.bicycle_road == "yes" or data.cyclestreet == "yes") and ((data.cycleway_left == "track" and is_road_surface(data.cycleway_surface)) or (data.cycleway_right == "track" and is_road_surface(data.cycleway_surface))) then --https://www.openstreetmap.org/way/11550988
        result.forward_speed = speed * cycleWayMultiplicator
        result.backward_speed = speed * cycleWayMultiplicator
      else --https://www.openstreetmap.org/way/970634864
        result.forward_speed = speed
        result.backward_speed = speed
      end
    elseif (data.highway == "unclassified" or data.highway == "service" or data.highway == "tertiary") and is_road_surface(surface) then
      -- allowed-but-unlisted surface (gravel) -> fall back to the highway speed (0 is preserved: truthy in Lua)
      local road_speed = profile.surface_speeds[surface] or speed
      -- Gravel takes the MIN of the paved-surface speed and the (possibly deliberately-lowered) highway
      -- base: a discouraged asphalt tertiary (default_speed/3) must stay slow instead of the asphalt
      -- surface restoring it to default_speed, so quieter service/living streets win. Road unchanged.
      if cfg.profile == "gravel" then
          road_speed = math.min(road_speed, speed)
      end
      result.forward_speed = road_speed
      result.backward_speed = road_speed
    elseif isBridgePassable(data) then
      if not data.highway or data.highway == '' then
        result.forward_speed = 0
        result.backward_speed = 0
      elseif (data.highway == "footway" and data.bicycle == "designated") then
        result.forward_speed = 16
        result.backward_speed = 16
      elseif (data.highway == "footway") then
        -- Pedestrian footbridge (highway=footway, bridge=yes, no bicycle=designated). VERY_LOW_SPEED
        -- makes it a last resort WITHOUT blocking it, so the outcome is decided by whether an
        -- alternative exists, which is exactly what we want:
        --   * has a parallel road/path  -> the alternative wins, the footbridge is avoided.
        --     e.g. the Girona/Onyar bridges (ways 61945564 / 61946652 / 61946755, riverbank roads
        --     ~30 m away) -> OsrmRoutingSpainTest. Surface does NOT discriminate here: Peixateries
        --     Velles (61946755) is surface=wood yet must be avoided, so we can't gate on paved-ness.
        --   * genuinely the only crossing -> no cheaper route exists, so OSRM still rides it.
        --     e.g. https://www.openstreetmap.org/way/42965975 (surface=wood, the only way).
        -- LOW_SPEED here made the footbridge attractive enough to ride even when a road existed, which
        -- broke the Onyar avoidance. https://www.openstreetmap.org/way/352605114 (has a road) -> avoided.
        result.forward_speed = VERY_LOW_SPEED
        result.backward_speed = VERY_LOW_SPEED
      else
        result.forward_speed = 16
        result.backward_speed = 16
      end
      data.way_type_allows_pushing = true
    -- Only real highways: a non-highway object carrying a tracktype (man_made=cutline firebreak, man_made=heap)
    -- passes the man_made routability gate in handle_bicycle_tags, and grade2 rides at the TOP gravel speed —
    -- Cyprus firebreak way 1258711060 was routed as prime gravel while the compact tiles (highways only) had
    -- no data for it. Without a highway it falls through to speed 0.
    elseif tracktype and profile.tracktype_speeds[tracktype] and data.highway and data.highway ~= '' then
      result.forward_speed = speed
      result.backward_speed = speed
      data.way_type_allows_pushing = true
    elseif profile.route_speeds[data.route] then
      -- ferries (doesn't cover routes tagged using relations). Unreachable: speed_handler returns early on
      -- route=ferry, kept in step with it.
      result.forward_mode = mode.ferry
      result.backward_mode = mode.ferry
      result.forward_speed = profile.route_speeds[data.route]
      result.backward_speed = profile.route_speeds[data.route]
    -- railway platforms (old tagging scheme)
    elseif data.railway and profile.platform_speeds[data.railway] then
      result.forward_speed = profile.platform_speeds[data.railway]
      result.backward_speed = profile.platform_speeds[data.railway]
      data.way_type_allows_pushing = true
    -- public_transport platforms (new tagging platform)
    elseif data.public_transport and profile.platform_speeds[data.public_transport] then
      result.forward_speed = profile.platform_speeds[data.public_transport]
      result.backward_speed = profile.platform_speeds[data.public_transport]
      data.way_type_allows_pushing = true
    -- railways
    elseif profile.use_public_transport and data.railway and profile.railway_speeds[data.railway] and profile.access_tag_whitelist[data.access] then
      result.forward_mode = mode.train
      result.backward_mode = mode.train
      result.forward_speed = profile.railway_speeds[data.railway]
      result.backward_speed = profile.railway_speeds[data.railway]
    elseif data.amenity and profile.amenity_speeds[data.amenity] then
      -- parking areas
      result.forward_speed = profile.amenity_speeds[data.amenity]
      result.backward_speed = profile.amenity_speeds[data.amenity]
      data.way_type_allows_pushing = true
    elseif (data.highway == "footway" or data.highway == "path") and data.bicycle == "designated" and is_road_surface(surface) then --https://www.openstreetmap.org/way/704522241
      -- Segregated bicycle paths tagged footway/path with designated access: good cycling infra, boosted
      -- x2 like a cycleway. The surface gate is the ONLY per-profile difference, in boost_cycle_surface():
      -- road boosts genuinely paved paths; gravel boosts UNPAVED ones (a paved designated path on gravel
      -- stays a plain connector at its base speed). Same split as the cycleway branch above.
      local base_speed = surface_speed_for(profile, data, surface) or profile.default_speed
      if cfg.profile == "gravel" then
        -- gravel: x2 an UNPAVED designated path (dedicated gravel cycle infra); paved stays a connector.
        if boost_cycle_surface(surface) then
          base_speed = base_speed * 2
        end
      elseif base_speed == profile.default_speed then
        -- road: x2 a plain paved designated path (cycleway-grade); leave specific rough surfaces as-is.
        base_speed = base_speed * 2
      end
      result.forward_speed = base_speed
      result.backward_speed = base_speed
      data.way_type_allows_pushing = true
    elseif data.highway == "footway" and data.bicycle == "permissive" then --https://www.openstreetmap.org/way/249681202
      result.forward_speed = 5
      result.backward_speed = 5
      data.way_type_allows_pushing = true
    elseif (data.highway == "footway" or data.highway == "path")
        and data.segregated == "yes" and data.cycleway_surface and data.bicycle ~= "no" and cfg.profile == "gravel" then
      -- https://www.openstreetmap.org/way/1421693779 — a segregated foot+cycle way (segregated=yes +
      -- cycleway:surface set, cyclists not forbidden) that OSM maps as highway=footway, often
      -- footway=crossing. This is genuine cycle infra: the cycle lane mapped onto the footway object, NOT a
      -- pedestrian sidewalk. It must NOT be crushed to the paved-footway VERY_LOW (0.5 km/h), which forced
      -- OSRM to detour around a short crossing. Speed mirrors the segregated designated-path branch below:
      -- on gravel a paved cycleway stays a plain default_speed connector (boost_cycle_surface false for
      -- paved), on road a paved cycleway is boosted x2. Uses the cycleway:surface when present.
      local cycle_surface = data.cycleway_surface or surface
      local base_speed = profile.surface_speeds[cycle_surface] or profile.default_speed
      if boost_cycle_surface(cycle_surface) then
        base_speed = base_speed * 2
      end
      result.forward_speed = base_speed
      result.backward_speed = base_speed
      data.way_type_allows_pushing = true
    elseif cfg.profile == "gravel" and data.highway == "pedestrian"
        and surface and profile.surface_speeds[surface] and profile.surface_speeds[surface] > profile.default_speed then
      -- Pedestrian way (plaza / promenade / pedestrian street) with a mapped GOOD gravel surface
      -- (compacted/gravel/dirt): rideable, but pedestrian ways are pedestrian-PRIORITY, so cap at
      -- pedestrian_unpaved_speed — below a footway_unpaved gravel path, and below a real gravel road. A
      -- pedestrian way with NO surface tag or a paved surface is NOT promoted here (falls through to the
      -- walking/push fallback), so a mapped-surface pedestrian way is always preferred over a no-info one.
      -- Fixes ways 452988446 / 481169080 (pedestrian compacted) that used to collapse to walking speed
      -- (~3 km/h) because `pedestrian` is not in bicycle_speeds.
      --
      -- The cap used to be medium_speed, which the "unknown gravel" rung below ALSO used, so a mapped
      -- compacted pedestrian way and a bare untagged path tied and the shorter one won. Once that rung
      -- moved to its own unknown_gravel_speed the tie became a loss, and OSRM took the untagged path
      -- (OsrmRoutingRussiaGravelTest.preferCompactedPedestrianOverUntaggedPathTest, way 481169080 vs
      -- 514500583). Its own rung now, strictly above unknown_gravel_speed, which is what the "a KNOWN
      -- surface always beats no surface info" rule means. math.min preserves any mtb:scale/smoothness
      -- penalty.
      local ped_speed = math.min(speed, cfg.pedestrian_unpaved_speed or cfg.medium_speed)
      result.forward_speed = ped_speed
      result.backward_speed = ped_speed
      data.way_type_allows_pushing = true
    elseif cfg.profile == "gravel" and data.highway == "footway" then
      -- Footway handling for gravel. Three tiers, so a KNOWN surface is ALWAYS preferred over a footway
      -- with no surface info:
      --   * KNOWN unpaved surface (compacted/gravel/dirt, promoted above default_speed): ride at
      --     footway_unpaved_speed — well above asphalt, just below a real gravel road. e.g. way 31397951.
      --   * NO surface tag (and not a tagged sidewalk): rideable but UNKNOWN, so ride at medium_speed,
      --     strictly BELOW a known unpaved surface — a way whose surface is actually mapped always wins
      --     the tie. Park & greenway footways are routinely left untagged, so we still ride them (not
      --     VERY_LOW), just lower.
      --   * PAVED (sidewalk / asphalt / concrete / paving_stones): pedestrian infra alongside a road,
      --     kept at the footway base (VERY_LOW) so the road wins (way 164030241 sidewalk, way 736861895).
      -- De-promoting ALL footways (incl. gravel ones) pushed SA routes onto a dangerous no-safe-heatmap
      -- climb (Limassol safety test) and broke coverage legs on surface=gravel footways; the tiers fix both.
      -- bicycle=designated / permissive are handled by the branches above and never reach here.
      local surf_speed = surface and profile.surface_speeds[surface]
      if surf_speed and surf_speed > profile.default_speed then
        -- known unpaved surface: cap the promoted speed at footway_unpaved_speed (footway/pedestrian is
        -- narrow pedestrian infra, so a touch below a real gravel road). math.min preserves any mtb:scale
        -- / smoothness penalty already applied to `speed`.
        local footway_speed = math.min(speed, cfg.footway_unpaved_speed or cfg.medium_speed)
        result.forward_speed = footway_speed
        result.backward_speed = footway_speed
      elseif surface == nil and data.footway ~= "sidewalk" then
        -- no surface info: rideable but strictly below a known unpaved surface (medium_speed <
        -- footway_unpaved_speed). Never fully block a footway (you can dismount and push), so a
        -- hard-blocked (mtb:scale>=3, speed==0) way floors at VERY_LOW_SPEED rather than 0.
        local footway_speed = cfg.medium_speed
        if speed == 0 then
          footway_speed = VERY_LOW_SPEED
        end
        result.forward_speed = footway_speed
        result.backward_speed = footway_speed
      elseif data.footway == "crossing" then
        -- A road crossing (footway=crossing) is a SHORT (typically < 30 m) unavoidable link between cycle
        -- or road segments at a junction, NOT a ridable corridor. Crushing a paved crossing to VERY_LOW
        -- (0.5 km/h) imposes a ~200 s penalty for a ~27 m crossing, which forces long detours around the
        -- junction — e.g. way 1148347960 (paving_stones crossing) between cycleways 1263670608 and
        -- 1148349365, which pushed the route onto a ~490 m loop. Give crossings medium_speed so they stop
        -- being a barrier; a crossing can't form a path, so this never makes footways attractive to ride
        -- along (plain paved footways/sidewalks below stay VERY_LOW). A hard-blocked way (mtb:scale>=3,
        -- speed==0) still floors at VERY_LOW rather than being promoted.
        local crossing_speed = cfg.medium_speed
        if speed == 0 then
          crossing_speed = VERY_LOW_SPEED
        end
        result.forward_speed = crossing_speed
        result.backward_speed = crossing_speed
      else
        -- paved footway/pedestrian or a tagged sidewalk: keep VERY_LOW so the parallel road wins.
        local paved_speed = profile.bicycle_speeds[data.highway] or VERY_LOW_SPEED
        result.forward_speed = paved_speed
        result.backward_speed = paved_speed
      end
      data.way_type_allows_pushing = true
    elseif data.cycleway == "sidewalk" and data.foot == "yes" then
      result.forward_speed = LOW_SPEED
      result.backward_speed = LOW_SPEED
    elseif data.highway == "cycleway" and data.foot == "yes" and data.segregated == "no" and data.bicycle ~= "designated" and speed < profile.default_speed then
      -- https://www.openstreetmap.org/way/3677792
      -- good cycleways: https://www.openstreetmap.org/way/133749397 https://www.openstreetmap.org/way/133749411
      result.forward_speed = profile.walking_speed
      result.backward_speed = profile.walking_speed
    elseif profile.bicycle_speeds[data.highway] then
      -- A vehicle-road highway type WITHOUT a surface tag is paved-by-default and rideable ONLY on the
      -- gravel profile: gravel bikes are fine on an untagged rural road, so don't crush it to
      -- walking_speed (without this an UNTAGGED residential — no surface, no name, no bicycle tag — got
      -- ~walking speed and OSRM detoured around it, e.g. the missed left turn at 34.715932,33.073324).
      -- For the ROAD profile a surface-less road (one OSMGraphMapper.surfaceForGraph did not call
      -- paved, e.g. `source=bing` way 180885389) is almost always
      -- unpaved and must NOT be ridable — keep the original missing-surface walking fallback for it.
      local is_vehicle_road = data.highway == "residential" or data.highway == "unclassified"
          or data.highway == "tertiary" or data.highway == "secondary" or data.highway == "primary"
          or data.highway == "living_street" or data.highway == "road"
      if speed >= profile.default_speed and not surface and not (is_vehicle_road and cfg.profile == "gravel") then
        if (data.highway == "cycleway" or data.bicycle == "designated") then
          speed = profile.walking_speed * 2
        else
          speed = profile.walking_speed
        end
      end
      local fallback_surface_speed = surface and surface_speed_for(profile, data, surface)
      if (surface and fallback_surface_speed and fallback_surface_speed < speed) then
        speed = fallback_surface_speed
      end
      result.forward_speed = speed
      result.backward_speed = speed
      data.way_type_allows_pushing = true
  --   elseif data.access and profile.access_tag_whitelist[data.access]  then -- https://www.openstreetmap.org/way/33475758
  --     -- unknown way, but valid access tag
  --     local speed = profile.default_speed
  --     if not data.surface then
  --       speed = speed / 3
  --     end
  --     result.forward_speed = speed
  --     result.backward_speed = speed
  --     data.way_type_allows_pushing = true
    end

    -- Gravel: a bare track/path/bridleway with NO road specifics (no surface, tracktype, smoothness,
    -- or mtb:scale) is an "unknown gravel" way. Ride it above asphalt (default_speed) so it is preferred
    -- over paved connectors, but below a known-good gravel surface (GRAVEL_SPEED). Heatmap popularity
    -- then breaks ties.
    -- (Without this they kept default_speed = asphalt, so a paved road of equal length always won.)
    --
    -- TRACK and PATH take unknown_gravel_speed; so does a bridleway anyone may legally cycle. A HORSE
    -- bridleway (see is_cycle_legal_bridleway) deliberately keeps medium_speed. The rung used
    -- to read cfg.medium_speed for all three, and gravel.lua has since pinned that to 10 = default_speed
    -- for the sand/grade5 tier — so the rule granted NO preference at all and in fact sat BELOW
    -- unclassified (default_speed * 1.5 = 15). Not a rounding detail where surface tagging is sparse: in a
    -- Chilterns bbox 2 498 km of track and 2 607 km of path carry no surface tag, against ~1 200 km and
    -- ~1 430 km that do, so most of England's off-road network was priced at or under the tarmac beside it.
    -- Horse bridleways are held back because raising them would contradict two standing decisions at once —
    -- bicycle_speeds.bridleway = VERY_LOW_SPEED in gravel.lua and the matching HG carve-out in
    -- TrafficDumpCsvTask.isHorseInfrastructure — and would put an UNTAGGED bridleway 40x above its
    -- surface=ground twin. Whether Britain's public bridleways deserve their own re-tune is a separate
    -- question with its own evidence; this rung must not decide it as a side effect.
    --
    -- Its own constant so the two tiers can no longer drift into each other; falls back to medium_speed
    -- for any profile that does not set one.
    --
    -- NOTE this rung (20) sits ABOVE the known-rough rungs — smoothness=very_bad / sand / grade5 are all
    -- held at 10. That reverses the old "explicit tagging always wins" line, deliberately: those tags are
    -- evidence the ground is BAD, while an untagged track is merely unsurveyed, and the whole point of the
    -- rung is to beat the paved connectors that sit at 10-15. A way cannot be preferred over tarmac without
    -- also being preferred over ground someone has recorded as worse than tarmac.
    -- Applied as a RAISE (math.max), never an override. bicycle=designated used to be excluded here
    -- because "a designated cycle path is not unknown — the dedicated-cycle-infra branch above already gave
    -- it the unpaved x2 boost, and capping it to medium_speed would throw that away". That was right while
    -- the rung was a 10 km/h CAP; now that it is a 20 km/h raise the exclusion inverted the ladder — a bare
    -- bicycle=designated way kept 10 (a bridleway, 0.5) while a completely UNTAGGED one rode at 20, i.e. the
    -- strongest cycle tag a mapper can write was the one being punished. And since Java's
    -- isCycleLegalBridleway counts `designated` as cycle-legal, the exclusion also made the profile and the
    -- CSV price exactly the ways this change insists they must agree on differently. math.max keeps the
    -- original protection (a way already faster than the rung is untouched) without either problem.
    if cfg.profile == "gravel"
        and (data.highway == "track" or data.highway == "path" or data.highway == "bridleway")
        and not surface and not tracktype and not data.smoothness and not data.mtb_scale then
      -- Spelled out rather than as `cond and a or b`: that idiom silently falls through to `b` whenever
      -- `a` is nil, so a profile without medium_speed would hand horse bridleways the very rung they are
      -- excluded from.
      local unknown_gravel_speed
      if data.highway == "bridleway" and not is_cycle_legal_bridleway(way, data) then
        unknown_gravel_speed = cfg.medium_speed
      else
        unknown_gravel_speed = cfg.unknown_gravel_speed or cfg.medium_speed
      end
      if result.forward_mode ~= mode.inaccessible and result.forward_speed and result.forward_speed > 0 then
        result.forward_speed = math.max(result.forward_speed, unknown_gravel_speed)
      end
      if result.backward_mode ~= mode.inaccessible and result.backward_speed and result.backward_speed > 0 then
        result.backward_speed = math.max(result.backward_speed, unknown_gravel_speed)
      end
    end

    if data.smoothness and profile.smoothness_speeds[data.smoothness] ~= nil then
      local smoothness_speed = profile.smoothness_speeds[data.smoothness]
      if smoothness_speed == 0 then
        -- gravel keeps rough-but-rideable smoothness usable (medium_speed) so recorded gravel rides
        -- on horrible-smoothness tracks are followed; road keeps the punitive LOW_SPEED (medium_speed nil).
        local rough_speed = cfg.medium_speed or LOW_SPEED
        if is_road_surface(surface) then -- https://www.openstreetmap.org/way/938099187 https://www.openstreetmap.org/way/454657895
          result.forward_speed = rough_speed
          result.backward_speed = rough_speed
        else
          result.forward_speed = 0
          result.backward_speed = 0
        end
      end
    end

    if not isRoadBicycleAllowed(profile, data) and result.forward_speed > 0 and (lanes >= 2 and data.oneway == "yes" and data.maxspeed >= 80 and (data.highway == "primary" or data.highway == "trunk")) then
      result.forward_speed = result.forward_speed / 10
      result.backward_speed = result.backward_speed / 10
    end

    -- Boost roads that explicitly prohibit trucks (likely quieter for cycling)
    if hgv == "no" and result.forward_speed > 0 then
      result.forward_speed = result.forward_speed * 1.2
      result.backward_speed = result.backward_speed * 1.2
    end
  end

  -- A road that is one-way for cars can still be legally ridden in the opposite direction when it
  -- carries a contraflow cycle lane. OSM's explicit marker is oneway:bicycle=no (handled by the
  -- oneway_bicycle branches in oneway_handler), but a large share of ways only carry the
  -- infrastructure tags:
  --   * cycleway:both=<lane|track|share_busway> puts cycle infrastructure on BOTH sides of a
  --     one-way street, which in practice means one of the two sides runs against the traffic
  --     direction. An inference, not a certainty -- the strict markers are oneway:bicycle=no and
  --     cycleway:*:oneway=-1, and this must not be extended as if it were proof. Keying off :both
  --     rather than :left keeps it independent of the driving side -- in left-hand-traffic
  --     countries the left side is the WITH-traffic one.
  --   * the deprecated cycleway[:left|:right]=opposite* scheme says "contraflow" outright.
  -- The cycleway:both inference is ours. Stock OSRM reopens the reverse direction only for the
  -- opposite* values: its cycleway_handler runs AFTER oneway_handler, so is_twoway is already false
  -- on a oneway road and 'lane' is not in opposite_cycleway_tags. (osm.org's routed-bike does ride
  -- the way below westbound, but as mode=pushing_bike -- the FOSSGIS profile lets you WALK a bike
  -- against a oneway. That would open every oneway street backward at walking speed; this rule
  -- stays on the ~25 Saxony ways that actually advertise infrastructure on both sides.)
  -- e.g. https://www.openstreetmap.org/way/1445435407 -- a 2.7m carriageway-merge stub of Riesaer
  -- Straße (Leipzig) whose oneway=yes dead-ends the entire westbound carriageway.
  local function has_contraflow_cycleway(profile, data)
    if data.cycleway_both and profile.contraflow_cycleway_tags[data.cycleway_both] then
      return true
    end
    return (data.cycleway and profile.opposite_cycleway_tags[data.cycleway])
        or (data.cycleway_left and profile.opposite_cycleway_tags[data.cycleway_left])
        or (data.cycleway_right and profile.opposite_cycleway_tags[data.cycleway_right])
  end

  local function oneway_handler(profile,way,result,data)
    -- oneway
    data.implied_oneway = data.junction == "roundabout" or data.junction == "circular" or data.highway == "motorway"
    data.reverse = false

    -- Only the plain oneway=* branches consult this: an explicit oneway:bicycle wins over any
    -- inferred contraflow. implied_oneway is excluded here rather than relying on branch order,
    -- because a roundabout/motorway tagged oneway=yes outright takes the oneway branch below and
    -- would otherwise be opened backward.
    local contraflow = has_contraflow_cycleway(profile, data) and not data.implied_oneway

    if data.oneway_bicycle == "yes" or data.oneway_bicycle == "1" or data.oneway_bicycle == "true" then
      result.backward_mode = mode.inaccessible
    elseif data.oneway_bicycle == "no" or data.oneway_bicycle == "0" or data.oneway_bicycle == "false" then
     -- prevent other cases
    elseif data.oneway_bicycle == "-1" then
      result.forward_mode = mode.inaccessible
      data.reverse = true
    elseif data.oneway == "yes" or data.oneway == "1" or data.oneway == "true" then
      if not contraflow then
        result.backward_mode = mode.inaccessible
      end
    elseif data.oneway == "no" or data.oneway == "0" or data.oneway == "false" then
      -- prevent other cases
    elseif data.oneway == "-1" then
      if not contraflow then
        result.forward_mode = mode.inaccessible
      end
      data.reverse = true
    elseif data.implied_oneway then
      result.backward_mode = mode.inaccessible
    end
  end

  local function cycleway_handler(profile,way,result,data)
    -- cycleway
    data.has_cycleway_forward = false
    data.has_cycleway_backward = false
  --data.is_twoway = result.forward_mode ~= mode.inaccessible and result.backward_mode ~= mode.inaccessible and not data.implied_oneway https://github.com/Project-OSRM/osrm-backend/issues/7138
    data.is_twoway = data.forward_mode ~= mode.inaccessible and data.backward_mode ~= mode.inaccessible and not data.implied_oneway

    -- cycleways on normal roads
    if data.is_twoway then
      if data.cycleway and profile.cycleway_tags[data.cycleway] then
        data.has_cycleway_backward = true
        data.has_cycleway_forward = true
      end
      if (data.cycleway_right and profile.cycleway_tags[data.cycleway_right]) or (data.cycleway_left and profile.opposite_cycleway_tags[data.cycleway_left]) then
        data.has_cycleway_forward = true
      end
      if (data.cycleway_left and profile.cycleway_tags[data.cycleway_left]) or (data.cycleway_right and profile.opposite_cycleway_tags[data.cycleway_right]) then
        data.has_cycleway_backward = true
      end
    else
      local has_twoway_cycleway = (data.cycleway and profile.opposite_cycleway_tags[data.cycleway]) or (data.cycleway_right and profile.opposite_cycleway_tags[data.cycleway_right]) or (data.cycleway_left and profile.opposite_cycleway_tags[data.cycleway_left])
      local has_opposite_cycleway = (data.cycleway_left and profile.opposite_cycleway_tags[data.cycleway_left]) or (data.cycleway_right and profile.opposite_cycleway_tags[data.cycleway_right])
      local has_oneway_cycleway = (data.cycleway and profile.cycleway_tags[data.cycleway]) or (data.cycleway_right and profile.cycleway_tags[data.cycleway_right]) or (data.cycleway_left and profile.cycleway_tags[data.cycleway_left])

      -- set cycleway even though it is an one-way if opposite is tagged
      if has_twoway_cycleway then
        data.has_cycleway_backward = true
        data.has_cycleway_forward = true
      elseif has_opposite_cycleway then
        if not data.reverse then
          data.has_cycleway_backward = true
        else
          data.has_cycleway_forward = true
        end
      elseif has_oneway_cycleway then
        if not data.reverse then
          data.has_cycleway_forward = true
        else
          data.has_cycleway_backward = true
        end

      end
    end

    if data.has_cycleway_backward then
      result.backward_mode = mode.cycling
      result.backward_speed = profile.bicycle_speeds["cycleway"]
    end

    if data.has_cycleway_forward then
      result.forward_mode = mode.cycling
      result.forward_speed = profile.bicycle_speeds["cycleway"]
    end
  end

  local function width_handler(profile,way,result,data)
    if profile.exclude_cargo_bike then
      local cargo_bike = way:get_value_by_key("cargo_bike")
      if cargo_bike and cargo_bike == "no" then
        result.forward_mode = mode.inaccessible
        result.backward_mode = mode.inaccessible
      end
    end

    if profile.width then
      local width = way:get_value_by_key("width")
      if width then
        local width_meter = Measure.parse_value_meters(width)
        if width_meter and width_meter < profile.width then
          result.forward_mode = mode.inaccessible
          result.backward_mode = mode.inaccessible
        end
      end
    end
  end

  local function bike_push_handler(profile,way,result,data)
    if (data.route == "ferry") then
      return;
    end
    -- pushing bikes - if no other mode found
    if result.forward_mode == mode.inaccessible or result.backward_mode == mode.inaccessible or
      result.forward_speed == -1 or result.backward_speed == -1 then
      if data.foot ~= 'no' then
        local push_forward_speed = nil
        local push_backward_speed = nil

        if profile.pedestrian_speeds[data.highway] then
          push_forward_speed = profile.pedestrian_speeds[data.highway]
          push_backward_speed = profile.pedestrian_speeds[data.highway]
        elseif data.man_made and profile.man_made_speeds[data.man_made] then
          push_forward_speed = profile.man_made_speeds[data.man_made]
          push_backward_speed = profile.man_made_speeds[data.man_made]
        else
          if data.foot == 'yes' then
            push_forward_speed = profile.walking_speed
            if not data.implied_oneway then
              push_backward_speed = profile.walking_speed
            end
          elseif data.foot_forward == 'yes' then
            push_forward_speed = profile.walking_speed
          elseif data.foot_backward == 'yes' then
            push_backward_speed = profile.walking_speed
          elseif data.way_type_allows_pushing then
            -- Half walking_speed, NOT walking_speed. These segments still get the traffic CSV's cycling
            -- popularity multiplier (up to *2.5 on a busy cycle corridor) applied on top, because the CSV
            -- is keyed on node pairs and knows nothing about travel mode. At the plain walking_speed a
            -- pushed bike therefore ends up modelled at ~7.6 km/h -- faster than anyone walks a bike, and
            -- cheap enough that OSRM would walk 175 m the wrong way down the oneway:bicycle=yes Prager
            -- Straße sidepath (Leipzig, way 331359824) rather than ride round to its legal end. Halving the
            -- base lands the effective pace back at ~3.8 km/h, so pushing stays what it should be: a last
            -- resort for the final few tens of metres when the destination itself sits on a way you may not
            -- ride (way 331359824 again, where the alternative is a 1000 m loop).
            local push_speed = profile.walking_speed / 2
            push_forward_speed = push_speed
            if not data.implied_oneway and not (data.oneway == "yes" or data.oneway == "1" or data.oneway == "true" or data.oneway == "-1") then
              push_backward_speed = push_speed
            end
          end
        end

        if push_forward_speed and (result.forward_mode == mode.inaccessible or result.forward_speed == -1) then
          result.forward_mode = mode.pushing_bike
          result.forward_speed = push_forward_speed
        end
        if push_backward_speed and (result.backward_mode == mode.inaccessible or result.backward_speed == -1)then
          result.backward_mode = mode.pushing_bike
          result.backward_speed = push_backward_speed
        end

      end

    end

    -- dismount
    if data.bicycle == "dismount" then
      result.forward_mode = mode.pushing_bike
      result.backward_mode = mode.pushing_bike
      result.forward_speed = VERY_LOW_SPEED
      result.backward_speed = VERY_LOW_SPEED
    end
  end

  local function safety_handler(profile,way,result,data)
    -- convert duration into cyclability
    if profile.properties.weight_name == 'cyclability' then
      local safety_penalty = profile.unsafe_highway_list[data.highway] or 1.
      local is_unsafe = safety_penalty < 1

      -- primaries that are one ways are probably huge primaries where the lanes need to be separated
      if is_unsafe and data.highway == 'primary' and not data.is_twoway then
        safety_penalty = safety_penalty * 0.5
      end
      if is_unsafe and data.highway == 'secondary' and not data.is_twoway then
        safety_penalty = safety_penalty * 0.6
      end

      local forward_is_unsafe = is_unsafe and not data.has_cycleway_forward
      local backward_is_unsafe = is_unsafe and not data.has_cycleway_backward
      local is_undesireable = data.highway == "service" and profile.service_penalties[data.service]
      local forward_penalty = 1.
      local backward_penalty = 1.
      if forward_is_unsafe then
        forward_penalty = math.min(forward_penalty, safety_penalty)
      end
      if backward_is_unsafe then
         backward_penalty = math.min(backward_penalty, safety_penalty)
      end

      if is_undesireable then
         forward_penalty = math.min(forward_penalty, profile.service_penalties[data.service])
         backward_penalty = math.min(backward_penalty, profile.service_penalties[data.service])
      end

      if result.forward_speed > 0 then
        -- convert from km/h to m/s
        result.forward_rate = result.forward_speed / 3.6 * forward_penalty
      end
      if result.backward_speed > 0 then
        -- convert from km/h to m/s
        result.backward_rate = result.backward_speed / 3.6 * backward_penalty
      end
      if result.duration > 0 then
        result.weight = result.duration / forward_penalty
      end
    end
  end

  local function handle_bicycle_tags(profile,way,result,data)
      -- initial routability check, filters out buildings, boundaries, etc
    data.route = way:get_value_by_key("route")
    data.man_made = way:get_value_by_key("man_made")
    data.railway = way:get_value_by_key("railway")
    data.amenity = way:get_value_by_key("amenity")
    data.public_transport = way:get_value_by_key("public_transport")
    data.bridge = way:get_value_by_key("bridge")
    data.construction = way:get_value_by_key("construction")

    if (not data.highway or data.highway == '') and
    (not data.route or data.route == '') and
    (not profile.use_public_transport or not data.railway or data.railway=='') and
    (not data.amenity or data.amenity=='') and
    (not data.man_made or data.man_made=='') and
    (not data.public_transport or data.public_transport=='') and
    (not data.bridge or data.bridge=='')
    then
      return false
    end

    -- access
    data.access = find_access_tag(way, profile.access_tags_hierarchy)
    if data.access and profile.access_tag_blacklist[data.access] then
      return false
    end

    -- other tags
    data.junction = way:get_value_by_key("junction")
    data.maxspeed = parse_maxspeed(way)
    data.maxspeed_forward = Measure.get_max_speed(way:get_value_by_key("maxspeed:forward")) or 0
    data.maxspeed_backward = Measure.get_max_speed(way:get_value_by_key("maxspeed:backward")) or 0
    data.barrier = way:get_value_by_key("barrier")
    data.oneway = way:get_value_by_key("oneway")
    data.oneway_bicycle = way:get_value_by_key("oneway:bicycle")
    data.cycleway = way:get_value_by_key("cycleway")
    data.cycleway_left = way:get_value_by_key("cycleway:left")
    data.cycleway_right = way:get_value_by_key("cycleway:right")
    data.cycleway_both = way:get_value_by_key("cycleway:both")
    data.cycleway_surface = way:get_value_by_key("cycleway:surface")
    data.busway = way:get_value_by_key("busway")
    data.busway_left = way:get_value_by_key("busway:left")
    data.busway_right = way:get_value_by_key("busway:right")
    data.busway_both = way:get_value_by_key("busway:both")
    data.duration = way:get_value_by_key("duration")
    data.service = way:get_value_by_key("service")
    data.tracktype = way:get_value_by_key("tracktype")
    data.mtb_scale = way:get_value_by_key("mtb:scale")
    data.foot = way:get_value_by_key("foot")
    data.foot_forward = way:get_value_by_key("foot:forward")
    data.foot_backward = way:get_value_by_key("foot:backward")
    data.bicycle = way:get_value_by_key("bicycle")
    data.bicycle_road = way:get_value_by_key("bicycle_road")
    data.cyclestreet = way:get_value_by_key("cyclestreet")
    data.footway = way:get_value_by_key("footway")
    data.lanes = way:get_value_by_key("lanes")
    data.segregated =  way:get_value_by_key("segregated")
    data.name = way:get_value_by_key("name")
    data.ref = way:get_value_by_key("ref")
    data.lit = way:get_value_by_key("lit")

    --cycleway_handler(profile,way,result,data)
    speed_handler(profile,way,result,data)

    oneway_handler(profile,way,result,data)

    bike_push_handler(profile,way,result,data)

    -- width should be after bike_push
    --width_handler(profile,way,result,data)

    -- maxspeed
    limit( result, data.maxspeed, data.maxspeed_forward, data.maxspeed_backward )

    -- not routable if no speed assigned
    -- this avoid assertions in debug builds
    if result.forward_speed <= 0 and result.duration <= 0 then
      result.forward_mode = mode.inaccessible
    end
    if result.backward_speed <= 0 and result.duration <= 0 then
      result.backward_mode = mode.inaccessible
    end

    safety_handler(profile,way,result,data)
  end

  local function get_cycle_network_speed_boost(way, relations, profile)
    local boost = 1.0

    if not relations then
      return boost
    end


    local rel_id_list = relations:get_relations(way)

    for i, rel_id in ipairs(rel_id_list) do
      local rel = relations:relation(rel_id)
      local rel_id_num = rel:id()

      local rel_type = rel:get_value_by_key('type')
      local route_type = rel:get_value_by_key('route')
      local network = rel:get_value_by_key('network')

      local is_cycling_relation = false

      if rel_type == 'route' and profile.cycleway_route_types[route_type] then
        is_cycling_relation = true
      elseif rel_type == 'route_master' and profile.cycleway_route_types[route_type] then
        is_cycling_relation = true
      elseif rel_type == 'network' then
        local network_type = rel:get_value_by_key('network')
        if network_type and profile.cycleway_network_types[network_type] then
          is_cycling_relation = true
          network = network_type  -- Use network type for boost calculation
        end
      end

      if is_cycling_relation then
        if network and profile.cycleway_network_types[network] then
          -- Apply speed boost based on network hierarchy
          if network == 'lcn' then        -- Local cycling network
            boost = 2.5
          elseif network == 'rcn' then    -- Regional cycling network
            boost = 2.6
          elseif network == 'ncn' then    -- National cycling network
            boost = 2.7
          elseif network == 'icn' then    -- International cycling network
            boost = 2.8
          end
        else
          boost = 3
        end
      end
    end
    return boost
  end

  local function process_way(profile, way, result, relations)
    -- the initial filtering of ways based on presence of tags
    -- affects processing times significantly, because all ways
    -- have to be checked.
    -- to increase performance, prefetching and initial tag check
    -- is done directly instead of via a handler.

    -- in general we should try to abort as soon as
    -- possible if the way is not routable, to avoid doing
    -- unnecessary work. this implies we should check things that
    -- commonly forbids access early, and handle edge cases later.

    -- data table for storing intermediate values during processing

    local data = {
      -- prefetch tags
      highway = way:get_value_by_key('highway'),
      surface = way:get_value_by_key('surface'),
      smoothness = way:get_value_by_key('smoothness'),

      route = nil,
      man_made = nil,
      railway = nil,
      amenity = nil,
      public_transport = nil,
      bridge = nil,

      access = nil,

      junction = nil,
      maxspeed = nil,
      maxspeed_forward = nil,
      maxspeed_backward = nil,
      barrier = nil,
      oneway = nil,
      oneway_bicycle = nil,
      cycleway = nil,
      cycleway_left = nil,
      cycleway_right = nil,
      cycleway_both = nil,
      busway = nil,
      busway_left = nil,
      busway_right = nil,
      busway_both = nil,
      duration = nil,
      service = nil,
      foot = nil,
      foot_forward = nil,
      foot_backward = nil,
      bicycle = nil,

      way_type_allows_pushing = false,
      has_cycleway_forward = false,
      has_cycleway_backward = false,
      is_twoway = true,
      reverse = false,
      implied_oneway = false
    }

    -- Gravel: an unpaved way still tagged highway=construction but surveyed >=3 months ago is treated as a
    -- finished, rideable gravel track. Rewrite the highway type BEFORE the handler sequence so blocked_ways
    -- no longer drops it and surface=compacted/gravel earns GRAVEL_SPEED like any other track.
    if construction_ride_allowed(way, data) then
      data.highway = "track"
    end

    local handlers = Sequence {
      -- set the default mode for this profile. if can be changed later
      -- in case it turns we're e.g. on a ferry
      WayHandlers.default_mode,

      -- check various tags that could indicate that the way is not
      -- routable. this includes things like status=impassable,
      -- toll=yes and oneway=reversible
      WayHandlers.blocked_ways,

      -- compute speed taking into account way type, maxspeed tags, etc.
      WayHandlers.surface,

      -- our main handler
      handle_bicycle_tags,

      -- handle turn lanes and road classification, used for guidance
      WayHandlers.classification,

      -- handle allowed start/end modes
      WayHandlers.startpoint,

      -- handle roundabouts
      WayHandlers.roundabouts,

      -- set name, ref and pronunciation
      WayHandlers.names,

      -- set classes
      WayHandlers.classes,

      -- set weight properties of the way
      WayHandlers.weights,

      -- determine driving side (left/right) based on location
      WayHandlers.driving_side,

      --Relations.process_way_refs(way, relations, result)
    }

    WayHandlers.run(profile, way, result, data, handlers)

    if relations then
      local is_good_cycling_infrastructure = false

      if data.highway == "cycleway" then
        -- Road: an explicitly UNPAVED cycleway is not road-bike infrastructure, so a signed route must not lift
        -- it: the Pediaios linear-park cycleway in Nicosia (way 202730636, surface=compacted, on EuroVelo 8)
        -- went from LOW_SPEED 3 to min(default_speed, 3) * 2.8 = 8.4 km/h and the road profile rode it instead
        -- of the paved streets. A cycleway with no surface tag is still assumed paved. Gravel decides surface
        -- in its own branch below.
        is_good_cycling_infrastructure = cfg.profile ~= "road" or not data.surface or is_road_surface(data.surface)
      elseif (data.highway == "track" or data.highway == "residential") and data.surface and is_road_surface(data.surface) then -- https://www.openstreetmap.org/way/340134972 https://www.openstreetmap.org/way/100520383
        if cfg.profile == "gravel" then
          -- Gravel: a cycle-network track/residential is "good infrastructure" ONLY if it is UNPAVED --
          -- a good gravel road proven by the signed route, which we gently prefer (see the gravel branch
          -- in the boost block below). A PAVED one must NOT be boosted: the min(default_speed, speed)*2.5-2.8
          -- formula would lift it to ~26 km/h (near GRAVEL_SPEED 30) purely for lying on an rcn/lcn route,
          -- so the parallel gravel lost to the asphalt Radweg on Leipzig routes 2/3 (Störmthaler/Kulkwitzer/
          -- Zwenkauer). `is_road_surface` is ~"anything but mud" on gravel, so we gate on the explicit
          -- paved-surface set instead. Road profile is unchanged (else branch).
          is_good_cycling_infrastructure = not paved_surfaces[data.surface]
        else
          is_good_cycling_infrastructure = true
        end
      end

      local speed_boost = get_cycle_network_speed_boost(way, relations, profile)
      if is_good_cycling_infrastructure then
        if speed_boost > 1.0 then
          if cfg.profile == "gravel" then
            -- Gravel: gently prefer an UNPAVED gravel road that carries a signed cycle route over unsigned
            -- gravel (a network-tagged gravel road is proven good). Only UNPAVED ways are boosted: the
            -- track/residential branch above already gated to unpaved, but a network CYCLEWAY reaches here
            -- regardless of surface, so re-check -- a paved cycleway keeps its base speed (a paved connector
            -- is never boosted to gravel-parity). The road formula min(default_speed, speed)*2.5-2.8 is
            -- wrong here anyway -- it would DOWNGRADE 30 km/h gravel to min(10,30)*2.6 = 26. Instead apply a
            -- small tiered bonus to the gravel's OWN speed (lcn +10% .. icn +40%), capped so it can't run
            -- away and cause detours.
            if not (data.surface and paved_surfaces[data.surface]) then
              local gravel_bonus = 1.10 + (speed_boost - 2.5)   -- lcn 1.10 / rcn 1.20 / ncn 1.30 / icn 1.40
              local cap = cfg.default_speed * 4                 -- 40 km/h ceiling
              if result.forward_speed > 0 then
                result.forward_speed = math.min(result.forward_speed * gravel_bonus, cap)
              end
              if result.backward_speed > 0 then
                result.backward_speed = math.min(result.backward_speed * gravel_bonus, cap)
              end
            end
          else
            local forward_speed = profile.default_speed
            local backward_speed = profile.default_speed

            if (result.forward_speed < forward_speed) then
              forward_speed = result.forward_speed
            end
            if (result.backward_speed < backward_speed) then
              backward_speed = result.backward_speed
            end
            if forward_speed > 0 then
              result.forward_speed = forward_speed * speed_boost
              result.backward_speed = backward_speed * speed_boost
            else
              result.forward_speed = 5
              result.backward_speed = 5
              result.forward_mode = mode.cycling
              result.backward_mode = mode.cycling
            end
          end
        end
      elseif speed_boost > 1.0 and cfg.profile == "road" and data.highway
          and (is_road_surface(data.surface) or (not data.surface and not unsurfaced_by_default[data.highway])) then
        -- Road: any other highway on a signed cycle route (e.g. the B1 primary, way 149028841, on EuroVelo 8)
        -- gets a smaller boost than real cycling infrastructure: the network multiplier minus 1 (lcn 1.5 ..
        -- icn 1.8, unknown network 2.0) on the same min(default_speed, speed) base. The relation's state
        -- (proposed etc.) is not checked. Roads the safety rules slowed down (busy primary, service) are
        -- lifted by the same factor. Not lifted:
        --   - a direction at speed 0 (bicycle=no, motorway) stays closed, unlike the fallback above;
        --   - a pushed direction (pushing_bike: against a oneway, dismount, steps): its speed is calibrated
        --     for the traffic CSV multiplier (see bike_push_handler), so only ridden directions are boosted;
        --   - an explicitly unpaved way: the same rule as the unpaved cycleway above (Pediaios, way 202730636);
        --   - a track/path/footway/bridleway/pedestrian with no surface tag (usually unpaved);
        --   - ferries (route=ferry has no highway tag) keep their deliberately low speed;
        --   - a way already faster than the boosted speed (bicycle=designated path, cyclestreet at 50) is
        --     never slowed down by it.
        -- Gravel has its own branch below (unpaved ways only).
        local reduced_boost = speed_boost - 1.0
        if result.forward_speed > 0
            and (result.forward_mode == mode.cycling or result.forward_mode == mode.highway_cycling) then
          result.forward_speed = math.max(result.forward_speed,
              math.min(result.forward_speed, profile.default_speed) * reduced_boost)
        end
        if result.backward_speed > 0
            and (result.backward_mode == mode.cycling or result.backward_mode == mode.highway_cycling) then
          result.backward_speed = math.max(result.backward_speed,
              math.min(result.backward_speed, profile.default_speed) * reduced_boost)
        end
      elseif speed_boost > 1.0 and cfg.profile == "gravel" and data.highway
          and ((data.surface and not paved_surfaces[data.surface])
               or (not data.surface and unsurfaced_by_default[data.highway])) then
        -- Gravel: any other UNPAVED highway on a signed cycle route (unpaved path/unclassified/service/bridleway,
        -- a bare track or path) gets half the good-infrastructure bonus on its own speed: lcn +5%, rcn +10%,
        -- ncn +15%, icn +20%, unknown network +30%, under the same 40 km/h ceiling. Paved ways (and untagged
        -- road classes, assumed paved) are never lifted, as in the branch above (Leipzig). Only ridden
        -- directions are lifted, and never slowed down: a 50 km/h GRAVEL_SPEED1 way stays at 50, not the cap.
        -- The rough-smoothness ceiling below still applies afterwards.
        local half_bonus = 1 + (1.10 + (speed_boost - 2.5) - 1) / 2   -- lcn 1.05 / rcn 1.10 / ncn 1.15 / icn 1.20
        local cap = cfg.default_speed * 4                            -- 40 km/h ceiling
        if result.forward_speed > 0
            and (result.forward_mode == mode.cycling or result.forward_mode == mode.highway_cycling) then
          result.forward_speed = math.max(result.forward_speed, math.min(result.forward_speed * half_bonus, cap))
        end
        if result.backward_speed > 0
            and (result.backward_mode == mode.cycling or result.backward_mode == mode.highway_cycling) then
          result.backward_speed = math.max(result.backward_speed, math.min(result.backward_speed * half_bonus, cap))
        end
      end
    end

    -- Gravel: a ROUGH smoothness tag is a hard CEILING on the final way speed. Applied here, at the very
    -- end of process_way, so nothing downstream can lift a rough way back over it — speed_handler's own
    -- hgv=no *1.2 and the cycle-network gravel bonus (lcn +10% .. icn +40%, both above) each ran AFTER the
    -- surface/tracktype branches and would otherwise carry a very_bad track from 10 to 12-14 km/h.
    --
    -- Until now gravel's smoothness_speeds table was dead code: bike_common only consulted it in the
    -- `smoothness_speed == 0` branch of speed_handler, and gravel has no zero entries (very_bad was 3,
    -- horrible 0.5). So a track tagged smoothness=very_bad rode the full GRAVEL_SPEED2 40 on the strength of
    -- its surface/tracktype alone — see OSM ways 296107005 / 435708230 (grade4 very_bad) and 34229737 (dirt
    -- horrible), all indistinguishable from clean gravel.
    --
    -- Deliberately gated to ROUGH_SMOOTHNESS only, NOT the whole table: capping on the smooth end would
    -- reach beyond the problem and make an explicitly-tagged way slower than an identical untagged one
    -- (smoothness=bad would pull a compacted grade2 road 50 -> 40; smoothness=excellent would clip the
    -- hgv=no bonus 60 -> 50). The smoother entries stay informational, exactly as before this change.
    -- Mirrors GravelWayTags.ROUGH_SMOOTHNESS on the Java side (the gravel CSV's HG1 pin), lower-cased the
    -- same way so a Very_Bad tag can't take one path and not the other.
    --
    -- min(), never max(): a roughness tag may only LOWER the speed. The road profile is deliberately
    -- untouched — its table is tuned for the `== 0` branch.
    if cfg.profile == "gravel" and data.smoothness and ROUGH_SMOOTHNESS[string.lower(data.smoothness)] then
      local smoothness_cap = profile.smoothness_speeds[string.lower(data.smoothness)]
      if smoothness_cap and smoothness_cap > 0 then
        if result.forward_speed and result.forward_speed > 0 then
          result.forward_speed = math.min(result.forward_speed, smoothness_cap)
        end
        if result.backward_speed and result.backward_speed > 0 then
          result.backward_speed = math.min(result.backward_speed, smoothness_cap)
        end
      end
    end

    if data.highway == "cycleway" then
      -- Tier 6: a cycleway explicitly NOT separated from pedestrians (segregated=no) — a shared-use
      -- promenade/towpath rather than dedicated cycle infrastructure. process_turn treats tier 6
      -- exactly like tier 1 everywhere tier 1 was already honoured, so this split changes nothing on
      -- its own; it exists only so the slow-cycleway turn-cap bypass below does NOT apply here.
      -- Weaving through pedestrians makes junctions on such a path genuinely costly, and making them
      -- free let a 433 m Putney towpath shortcut (Thames Path, ways 3677792 / 1485123650, all
      -- segregated=no + foot=designated) beat the 498 m road line in OsrmRoutingUKTest.
      if data.segregated == "no" then
        result.highway_turn_classification = 6
      else
        result.highway_turn_classification = 1
      end
    elseif data.junction == "roundabout" or data.junction == "circular" then
      -- Tier 4: roundabout ring segment. Circulating the ring produces a chain of
      -- slight "turns" at every arm node that can sum to 100s+ for a 60m ring
      -- (Tartu Teemandi roundabout), so process_turn caps ring->ring turns.
      result.highway_turn_classification = 4
    else
      -- Tier 2: regular road with bike-specific infrastructure.
      -- Turning ONTO such a road is cheaper than a generic 3-lane road,
      -- but still more expensive than turning onto a dedicated cycleway.
      local friendly = profile.turn_friendly_cycleway_tags
      local has_cycleway_infra =
        (data.cycleway and friendly[data.cycleway]) or
        (data.cycleway_left and friendly[data.cycleway_left]) or
        (data.cycleway_right and friendly[data.cycleway_right]) or
        (data.cycleway_both and friendly[data.cycleway_both])
      local has_busway_lane =
        data.busway == "lane" or data.busway_left == "lane" or
        data.busway_right == "lane" or data.busway_both == "lane"
      if has_cycleway_infra or has_busway_lane then
        result.highway_turn_classification = 2
      else
        local maxspeed = data.maxspeed or 0
        local is_calm = (maxspeed > 0 and maxspeed <= 40)
        if is_calm then
          result.highway_turn_classification = 3
        elseif cfg.service_road_turn_penalties then
          -- Tiers 8 and 9: a service road off a trunk/primary and back, see service_road_turn_penalties.
          -- A calm one (tier 3) keeps its tier and costs nothing extra.
          local service_road_turn = way:get_value_by_key("routecycle:service_road_turn")
          if service_road_turn == "detour" then
            result.highway_turn_classification = 8
          elseif service_road_turn == "detour_at_path" then
            result.highway_turn_classification = 9
          end
        end
      end
    end

    -- Gravel: mark genuinely UNPAVED ways with a dedicated turn class (5) so process_turn can make
    -- gravel<->gravel turns nearly free. A winding forest/doubletrack line otherwise pays ~30 s per fork
    -- (MAX_TURN_PENALTY for fast edges) and loses to a straight paved road even when the gravel itself is
    -- faster per metre -- exactly the Leipzig route-4 south-forest case. This is the "prefer gravel over
    -- paved in general" tilt done on the gravel side (we do NOT touch the paved bicycle=designated boost,
    -- which is good cycle infra). "Unpaved" = a non-paved surface on ANY highway type (surface=gravel/
    -- dirt/ground/compacted/... on a track, road, unclassified, service, ...), OR a bare
    -- track/path/bridleway with no surface tag (unknown = gravel on this profile). A PAVED surface
    -- (asphalt/paved/concrete/paving_stones) is left unmarked so it keeps normal turn costs; the road
    -- profile is untouched.
    if cfg.profile == "gravel" then
      local surface = data.surface
      local is_unpaved_surface = surface and not paved_surfaces[surface]
      local is_bare_gravel_way = not surface
          and (data.highway == "track" or data.highway == "path" or data.highway == "bridleway")
      if is_unpaved_surface or is_bare_gravel_way then
        result.highway_turn_classification = 5
      end
      -- Gravel: steps get their own turn class (7) so process_turn can charge a FIXED cost for climbing
      -- onto a flight. Their 0.5 km/h is a cost per metre, so two 16 m flights of a footbridge cost only
      -- ~4 min and beat riding a busy road (Larnaca A3 footbridge at Kalo Chorio Junction, ways
      -- 1372597680 / 1372597681). Set after class 5, so a steps way tagged with an unpaved surface is
      -- still steps.
      if data.highway == "steps" then
        result.highway_turn_classification = 7
      end
    end

    -- Gravel: speed-0 accessible ways are LEFT excluded from the routing graph (speed 0 -> dropped),
    -- exactly like the road profile -- NO very_low_speed clamp here. An earlier version bumped every
    -- accessible speed-0 way (mud/woodchips/worst-smoothness/unknown-type -- the junk the road profile
    -- drops) to very_low_speed so it would stay matchable for future GPX map-matching. But routing and
    -- matching share one graph: that put those ways back as ~0.5 km/h stubs, and recorded points SNAPPED
    -- to a nearby junk stub instead of the real parallel road. Because the stubs are dead-ends / poorly
    -- connected, leg routing then detoured 14-27 km to reach the snapped point (osrm-routed showed 0.36
    -- km/h arrival segments). Real recorded gravel rides run on real roads / tagged gravel, not these
    -- stubs, so the stubs MUST stay excluded for coverage to pass. Speed tuning can't fix it (snapping is
    -- distance-based; a normal-speed stub still detours the same distance). If speed-0 GPX matchability is
    -- wanted later, build a dedicated match graph rather than polluting the routing graph.
  end

  local function process_turn(profile, turn)
    local MAX_TURN_PENALTY = 2000
    if turn.source_speed > profile.default_speed or turn.target_speed > profile.default_speed then
      MAX_TURN_PENALTY = 30
    end
    -- Don't apply turn penalty for going straight (angles close to 0 or 180)
    -- Intersection - is 180 turn in OSRM
    -- But U-turns should still get penalty

  --   print("Turn: angle=" .. turn.angle)
    local angle_abs = math.abs(turn.angle)

    -- Handle U-turns first with a simple base penalty
    if turn.is_u_turn then
      turn.duration = 1000
    -- No penalty for nearly straight movements
    elseif angle_abs < 10 then
      turn.duration = 0
    elseif angle_abs > 170 then
      -- Going straight through intersection (around 180 degrees)
      turn.duration = 0
    else
      -- Progressive penalty based on turn angle
      -- Small angles get small penalties, large angles get larger penalties
      -- Using a more linear approach with slight exponential growth

      local angle_factor = angle_abs / 180.0  -- Normalize to 0-1

      -- TODO: make 180 & uncomment limit with MAX_TURN_PENALTY
      -- Coefficient lowered 120 -> 40: the old value produced ~72-117s for a single
      -- junction turn, so in dense intersection areas (Tartu Põvvatu/Luunja, Limassol
      -- Fragklinou Rousvelt) a 2-3 turn direct route could cost 300-700s in turns alone
      -- and lose to a longer turn-avoiding detour. 40 gives realistic cycling turn costs
      -- (~10-40s) while preserving the angle/cross-traffic/lane structure below.
      local base_penalty = 70 * angle_factor * (1 + angle_factor)

      -- Adjust turn bias based on driving side
      -- In left-hand driving (UK, Cyprus, etc.): right turns cross traffic (more expensive)
      -- In right-hand driving: left turns cross traffic (more expensive)
      local is_left_hand_driving = turn.is_left_hand_driving
      local source_number_of_lanes = turn.source_number_of_lanes or 1
      if (source_number_of_lanes == 0) then
        source_number_of_lanes = 1
      end
      if (source_number_of_lanes > 5) then
        source_number_of_lanes = 5
      end

      -- Apply turn bias for left vs right turns
      if turn.angle >= 0.0 then
        -- Right turn
  --       print("Turn1: angle=" .. turn.angle .. ", base_penalty=" .. tostring(base_penalty) .. " turn_bias: " .. tostring(profile.turn_bias) .. " source_number_of_lanes: ".. tostring(source_number_of_lanes))
        if is_left_hand_driving then
          -- Right turns cross traffic in left-hand driving countries (UK, Cyprus, etc.)
          turn.duration = base_penalty * profile.turn_bias * 1.5 * source_number_of_lanes
        else
          -- Right turns are easier in right-hand driving countries
          turn.duration = base_penalty / profile.turn_bias
        end
      else
        -- Left turn
  --       print("Turn2: angle=" .. turn.angle .. ", base_penalty=" .. tostring(base_penalty) .. " turn_bias: " .. tostring(profile.turn_bias) .. " source_number_of_lanes: ".. tostring(source_number_of_lanes))
        if not is_left_hand_driving then
          -- Left turns cross traffic in right-hand driving countries
          turn.duration = base_penalty * profile.turn_bias * 1.5 * source_number_of_lanes
        else
          -- Left turns are easier in left-hand driving countries
          turn.duration = base_penalty / profile.turn_bias
        end
      end
    end

    if turn.is_u_turn then
      turn.duration = turn.duration + profile.properties.u_turn_penalty
    end

    if turn.has_traffic_light then
       turn.duration = turn.duration + profile.properties.traffic_light_penalty
    end

    local source_is_highway = (turn.source_mode == mode.highway_cycling)
    local target_is_highway = (turn.target_mode == mode.highway_cycling)
    -- A *_link ramp is the designated entrance/exit of a trunk/primary - entering the highway
    -- there is the normal transition and must not be punished, otherwise OSRM detours kilometers
    -- to a junction where a fast cycleway caps the penalty (Tartu: Teemandi trunk_link -> Lääneringtee).
    local via_link_ramp = turn.source_is_link or turn.target_is_link
    -- HIGHWAY_MODE_CHANGE_PENALTY: cost of getting on/off a primary/trunk (highway_cycling
    -- mode). Kept as high as possible to discourage needless hopping on/off main roads, but it
    -- must stay low enough that a genuinely quieter parallel corridor (which has to leave the
    -- primary and rejoin, paying this twice) can still win over staying on the high-traffic primary.
    -- Limassol case (start 34.9094,33.0581 -> 34.9149,33.0726): the quiet corridor costs ~533 +
    -- 2*PENALTY (two mode changes) and the high-traffic primary costs a fixed 632. So the quiet
    -- route wins only while 533 + 2*PENALTY < 632, i.e. PENALTY <= 49. Empirically 49 -> quiet
    -- route (weight 631); 50 -> primary route (632). Margin is ~1s, so this is the literal maximum.
    local HIGHWAY_MODE_CHANGE_PENALTY = 49
    if (source_is_highway ~= target_is_highway) and not via_link_ramp then
      turn.duration = turn.duration + HIGHWAY_MODE_CHANGE_PENALTY
    end
    turn.duration = math.min(turn.duration, MAX_TURN_PENALTY)

    --"cycleway"
    -- A dedicated cycleway (turn class 1) qualifies for the caps below on its own, without having to
    -- clear is_fast_road() as well. The speed visible here is the EXTRACT-stage lua speed, computed
    -- before osrm-customize applies the traffic CSV multipliers: an urban surface=paving_stones
    -- cycleway is 10 km/h at this point yet rides at 25 km/h in the customized graph (its *2.5
    -- heatmap token). Gating on that raw speed skipped this whole block for such corridors, so every
    -- junction where OSM splits a sidepath into separate ways kept a full uncapped angle penalty.
    -- Leipzig Ludwig-Erhard-Straße/Gerichtsweg: 22 + 55 + 70 + 32 s over four junctions, enough to
    -- make a 1754 m sidepath route lose to a 2541 m detour by 23 s.
    -- U-turns are excluded from the class-1 bypass: the cap below is a flat 0, which would also wipe
    -- the 1000 base + u_turn_penalty and make doubling back on a slow bidirectional cycleway free
    -- (out-and-back spurs). A fast cycleway already opened the gate before this change, so leaving
    -- U-turns to the speed test alone keeps every previously-reachable turn cost untouched.
    -- Class 6 (shared-use, segregated=no) is deliberately NOT in the bypass -- see process_way -- but
    -- it IS honoured by the tier-1 branch below, so a fast shared path keeps its pre-change free turn.
    local is_dedicated_cycleway = function(classification) return classification == 1 or classification == 6 end
    local source_is_fast_cycleway = is_fast_road(turn.source_speed, profile) or (turn.source_highway_turn_classification == 1 and not turn.is_u_turn)
    local target_is_fast_cycleway = is_fast_road(turn.target_speed, profile) or (turn.target_highway_turn_classification == 1 and not turn.is_u_turn)
    if (source_is_fast_cycleway or target_is_fast_cycleway) then
      if is_dedicated_cycleway(turn.source_highway_turn_classification) or is_dedicated_cycleway(turn.target_highway_turn_classification) then
        --turn.duration = math.min(turn.duration, 29)
        turn.duration = 0
        --turn_friendly_cycleway_tags
      elseif turn.source_highway_turn_classification == 2 or turn.target_highway_turn_classification == 2 then
        turn.duration = math.min(turn.duration, 39)
        --low speed
      elseif turn.source_highway_turn_classification == 3 or turn.target_highway_turn_classification == 3
          or turn.source_highway_turn_classification == 4 or turn.target_highway_turn_classification == 4 then
        turn.duration = math.min(turn.duration, 49)
      else
        -- Any other turn between fast roads (e.g. a sharp right turn from a
        -- residential street onto a 2-lane primary like Leoforos Amathountos).
        -- Such a turn can accumulate a very large penalty (right-turn cross-traffic
        -- x lanes + the +600 highway mode-change), exceeding the ~1000 cost of a
        -- 500m out-and-back "lollipop" (U-turn on the dual carriageway), so OSRM
        -- prefers the detour. We keep the turn expensive (it IS a bad turn) but cap
        -- it below the detour cost so a single direct turn is never worse than a
        -- 500m loop. Normal turns (< cap) are unaffected.
        turn.duration = math.min(turn.duration, 600) -- increase more?
      end
    end

    -- After every cap above, so a fast road does not swallow it.
    local service_tier = (source_is_highway and turn.target_highway_turn_classification)
        or (target_is_highway and turn.source_highway_turn_classification)
    if service_tier == 8 then
      turn.duration = turn.duration + cfg.service_road_turn_penalties.detour
    elseif service_tier == 9 then
      turn.duration = turn.duration + cfg.service_road_turn_penalties.detour_at_path
    end

    -- Circulating inside a roundabout ring is continuous riding, not discrete turns
    -- (Tartu Teemandi: 3-4 slight-left ring "turns" summed to ~90s for a 60m ring,
    -- making OSRM overshoot 1.1km past the destination instead of using the ring).
    if turn.source_highway_turn_classification == 4 and turn.target_highway_turn_classification == 4 then
      turn.duration = math.min(turn.duration, 5)
    end

    -- Gravel: a turn between two UNPAVED ways (class 5: gravel/dirt/ground surfaces, or bare gravel
    -- tracks -- forest/field forks) is trivial riding, not a real junction. Make it nearly free so a
    -- twisty gravel line is not turn-taxed out of contention against a straight paved road -- the general
    -- "prefer gravel over paved" goal, achieved on the gravel side without nerfing paved cycle infra.
    if cfg.profile == "gravel"
        and turn.source_highway_turn_classification == 5
        and turn.target_highway_turn_classification == 5 then
      turn.duration = math.min(turn.duration, 4)
    end

    -- Gravel: a fixed cost for getting onto a flight of steps (class 7, see process_way), added after every
    -- cap above. Carrying the bike up a staircase is an obstacle, not a slow road: per-metre speed alone left
    -- short flights cheaper than a road detour. A staircase that is the only way through is still allowed.
    -- Consecutive steps ways (7 -> 7) pay once. 1000 s, not 600: the B5 primary detour around that footbridge
    -- is itself priced ~3.5 km/h (busy primary), and at 600 the two flights (2066 s) still beat it (2200 s)
    -- northbound.
    local STEPS_ENTRY_PENALTY = 1000
    if cfg.profile == "gravel"
        and turn.target_highway_turn_classification == 7
        and turn.source_highway_turn_classification ~= 7 then
      turn.duration = turn.duration + STEPS_ENTRY_PENALTY
    end

  --   if profile.properties.weight_name == 'cyclability' then
  --     turn.weight = turn.duration
  --   end
  --   if turn.source_mode == mode.cycling and turn.target_mode ~= mode.cycling then
  --     turn.weight = turn.weight + profile.properties.mode_change_penalty
  --   end
  end

  return {
    setup = setup,
    process_way = process_way,
    process_node = process_node,
    process_turn = process_turn
  }
end

return BikeCommon
