// Regression cases for the Quartz -> QASM -> ROQC -> Quartz boundary.
// Use explicit checks, since the artifact builds with NDEBUG.
#include "quartz/tasograph/tasograph.h"

#include <cmath>
#include <iostream>
#include <stdexcept>

using namespace quartz;

namespace {
void check(bool ok, const char *message) {
  if (!ok) {
    throw std::runtime_error(message);
  }
}

double single_rz(const std::shared_ptr<Graph> &g) {
  check(g && g->gate_count() == 1 && g->specific_gate_count(GateType::rz) == 1,
        "expected exactly one Rz");
  const auto qasm = g->to_qasm();
  const auto begin = qasm.find("rz(");
  check(begin != std::string::npos, "missing Rz in serialized circuit");
  return std::stod(qasm.substr(begin + 3));
}
}  // namespace

int main() try {
  ParamInfo params;
  Context ctx({GateType::input_qubit, GateType::input_param, GateType::cx,
               GateType::h, GateType::rz, GateType::x, GateType::rx,
               GateType::ry, GateType::add},
              3, &params);
  auto parse = [&](const std::string &body) {
    auto g = Graph::from_qasm_str(
        &ctx, "OPENQASM 2.0;\ninclude \"qelib1.inc\";\nqreg q[2];\n" + body);
    check(g != nullptr, "failed to parse test circuit");
    return g;
  };

  const auto decimal = parse("rz(pi/8) q[0];\n");
  const auto round_trip = decimal->roqc_checked();
  check(std::abs(single_rz(round_trip) - std::acos(-1.) / 8) < 1e-15,
        "pi/8 lost precision across the ROQC boundary");
  check(decimal->hash_exact() == round_trip->hash_exact(),
        "ROQC round trip changed the search key");
  check(parse("rz(0.12500001) q[0];\n")->hash_exact() !=
            parse("rz(0.12500002) q[0];\n")->hash_exact(),
        "different rotations still share a six-decimal search key");

  const auto near_grid = parse("rz(4.71238902) q[0];\n");
  check(std::abs(single_rz(near_grid) - 4.71238902) < 1e-15,
        "a non-grid angle snapped to 3*pi/2");

  // Quartz stores the half-angle. The old threshold removed this Rz.
  auto tiny = parse("cx q[0],q[1];\nrz(0.0000015) q[0];\n");
  tiny->constant_and_rotation_elimination();
  check(tiny->gate_count() == 2, "Quartz removed a nonzero Rz");
  auto negative = parse("rz(-0.0000000000090725205) q[0];\n")->roqc_checked();
  check(std::abs(std::remainder(single_rz(negative), 2 * std::acos(-1.)) +
                 9.0725205e-12) < 1e-15,
        "ROQC lost a small negative rotation");

  // Repeated binary64 additions can drift past the zero threshold.
  std::string grid;
  for (int i = 0; i < 4096; ++i) {
    grid += "rz(pi/4) q[0];\n";
  }
  auto identity = parse(grid)->roqc_checked();
  check(identity && identity->gate_count() == 0,
        "an exact multiple of 2*pi left a residual rotation");
  return 0;
} catch (const std::exception &e) {
  std::cerr << e.what() << '\n';
  return 1;
}
