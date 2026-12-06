-- Map-matching profile: every road at one flat speed, both directions, no penalties.
-- For OSRM Match of Strava activities only (never route generation): Match drops a transition whose road path is
-- implausibly slow, so the speed/danger penalties of the routing profiles make roads people really ride (trunks,
-- dark tracks) unmatchable. Here every highway is equally plausible and the GPS alone decides.

api_version = 4

local SPEED_KMH = 25

-- Ways a bike may not use: OSRM class 'nobike'. A cycling activity is matched with exclude=nobike first
-- (OsrmRideMatcher), so a sidewalk or footway 2 m beside a cycle lane or road can't take the ride from it; a chunk
-- of the ride that then finds no line, or only a detour, is matched again without the exclude (a ride really on a
-- footway).
local foot_only_highways = { footway = true, pedestrian = true, steps = true, corridor = true }
local bike_allowed = { yes = true, designated = true, permissive = true, destination = true }
local bike_forbidden = { no = true, dismount = true }
-- Road crossings and the islands between them link a cycle lane to the road network: riders use them, and without
-- them a lane beside the road is unreachable on the bike ways, so the ride would stay on the road.
local crossing_footways = { crossing = true, traffic_island = true }

-- Ways a walker or runner doesn't use: OSRM class 'nofoot', excluded first for a walk, run or hike the same way.
-- foot=use_sidepath and a road whose every sidewalk is mapped as its own way (sidewalk=separate, or each side
-- separate|no) say the pedestrians are on that way beside it: the walk belongs on the sidewalk, not the road.
local foot_forbidden = { no = true, use_sidepath = true }
local foot_allowed = { yes = true, designated = true, permissive = true, destination = true }
local motorways = { motorway = true, motorway_link = true }
local sidewalk_elsewhere = { separate = true, no = true }

local function sidewalks_separate(way)
  local both = way:get_value_by_key('sidewalk:both') or way:get_value_by_key('sidewalk')
  if both == 'separate' then
    return true
  end
  local left = way:get_value_by_key('sidewalk:left')
  local right = way:get_value_by_key('sidewalk:right')
  return (left == 'separate' or right == 'separate')
      and sidewalk_elsewhere[left or 'none'] == true and sidewalk_elsewhere[right or 'none'] == true
end

local skip_highways = {
  proposed = true, construction = true, abandoned = true, disused = true, razed = true,
  platform = true, bus_stop = true, rest_area = true, services = true, elevator = true,
  emergency_bay = true, no = true,
}

function setup()
  return {
    properties = {
      weight_name                   = 'duration',
      max_speed_for_map_matching    = 60 / 3.6,
      continue_straight_at_waypoint = false,
      process_call_tagless_node     = false,
      use_turn_restrictions         = false,
      u_turn_penalty                = 0,
      traffic_signal_penalty        = 0,
    },
    classes    = { 'nobike', 'nofoot' },
    excludable = { { 'nobike' }, { 'nofoot' } },
  }
end

function process_node(profile, node, result)
end

function process_way(profile, way, result)
  local highway = way:get_value_by_key('highway')
  if not highway or skip_highways[highway] then
    return
  end
  if way:get_value_by_key('area') == 'yes' then
    return
  end
  local name = way:get_value_by_key('name')
  if name then
    result.name = name
  end
  result.forward_mode = mode.cycling
  result.backward_mode = mode.cycling
  result.forward_speed = SPEED_KMH
  result.backward_speed = SPEED_KMH
  local bicycle = way:get_value_by_key('bicycle')
  local foot_only = foot_only_highways[highway] and not bike_allowed[bicycle]
      and not crossing_footways[way:get_value_by_key('footway')]
  if bike_forbidden[bicycle] or foot_only then
    result.forward_classes['nobike'] = true
    result.backward_classes['nobike'] = true
  end
  local foot = way:get_value_by_key('foot')
  if foot_forbidden[foot] or (motorways[highway] and not foot_allowed[foot])
      or (not foot_allowed[foot] and not foot_only_highways[highway] and sidewalks_separate(way)) then
    result.forward_classes['nofoot'] = true
    result.backward_classes['nofoot'] = true
  end
end

function process_turn(profile, turn)
  turn.duration = 0
  turn.weight = 0
end

return {
  setup = setup,
  process_way = process_way,
  process_node = process_node,
  process_turn = process_turn,
}
