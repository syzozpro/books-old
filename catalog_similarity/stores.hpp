#pragma once
#include <array>

// Internal image only. The published map and final score entries are unchanged.
inline constexpr unsigned store_count = 5;
using StoreWeights = std::array<double, store_count>;
static_assert(sizeof(StoreWeights) == store_count * 8);
