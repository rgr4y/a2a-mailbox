"""Short, neutral words for generated channel names and nicks."""
from secrets import SystemRandom

WORDS = tuple('''
acorn alder amber anchor apple apricot arbor arrow aspen aster atlas aurora
badger bamboo banjo barley basil beacon beaver birch bison blossom bluff bonsai
breeze brook bunny cactus camel canoe canyon cargo cedar cello cherry cinder
clover cobalt comet condor copper coral cosmos cotton coyote crane cricket
cypress dahlia daisy delta dingo dolphin domino dune eagle ember falcon fennel
fern ferret finch fjord flint forest fossil fox gecko geyser ginger glacier
granite grove gull harbor hazel heron hickory hollow honey hornet husky ibis
iris ivory jackal jade jasper juniper kayak kelp kestrel kiwi koala lagoon
lantern larch lark lava lemon lilac lily linden llama lobster lotus lynx
magnet mango maple marble marsh meadow melon mesa meteor mint moose moss
nectar newt nimbus oak oasis ocelot olive onyx orbit orca osprey otter owl
panda papaya parrot pebble pelican pepper pigeon pine plum pollen poppy prairie
puffin quail quartz quill raven reef ridge river robin rocket rowan saffron
sage salmon sequoia shell sierra sparrow spruce squid stork summit swan tango
tapir thistle thrush thyme tiger topaz toucan tulip tundra turtle valley violet
walnut walrus willow wombat wren yak yarrow zebra zenith zephyr
breaker cobble dew drift echo fable glade hatch inlet jetty
'''.split())

_RANDOM = SystemRandom()


def pick(rand=None):
    """One word, chosen by `rand` (anything with .choice) or the system CSPRNG."""
    return (rand or _RANDOM).choice(WORDS)
