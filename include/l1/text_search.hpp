#pragma once
#include "l0/index.hpp"
#include <array>

namespace l1 {
// BM25, unique-term coverage, ordered/unordered adjacent-pair proximity, full phrase.
using Features = std::array<double, 5>;
struct Options {
    size_t limit = 20, candidates = 1000;
    double k1 = 1.2, b = 0.75;
    Features weights{1, 0, 0, 0, 0};
    std::string exclude_id;
    bool features = true;
};
struct Hit {
    uint32_t doc;
    double score;
    Features features{};
};
struct Result {
    std::vector<Hit> hits;
    uint64_t matches = 0, candidates = 0;
    l0::SearchStats stats;
    double retrieval_ms = 0, rerank_ms = 0, cpu_ms = 0;
};
// Proximity averages reciprocal minimum nonzero distance for adjacent query pairs.
// Phrase uses the full token sequence, including repeated terms; a single term has no phrase.
Features positional_features(const std::vector<std::string>& query,
                             const std::vector<std::vector<l0::Span>>& positions);
Result search(const l0::Index& index, std::string_view query, const Options& options = {});
} // namespace l1
