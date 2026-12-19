pub type QubitIndex = usize;
pub type Real = f64;
pub type GateIndex = usize;

// Angles closer than this (mod 2pi) are treated as equal
const ANGLE_EPS: Real = 1e-12;

// Reduce an angle to [0, 2pi), snapping values within ANGLE_EPS below 2pi to 0
pub fn norm_angle(theta: Real) -> Real {
    let two_pi = 2.0 * std::f64::consts::PI;
    let angle = theta.rem_euclid(two_pi);
    if two_pi - angle < ANGLE_EPS {
        0.0
    } else {
        angle
    }
}

// Rz has period 2*pi up to global phase. Keep exact grid additions on
// that grid, without snapping a nearby arbitrary angle onto it.
#[inline]
pub fn add_rz_angles(a: Real, b: Real) -> Real {
    use std::f64::consts::{FRAC_PI_4, TAU};
    let k = (a / FRAC_PI_4).round();
    let l = (b / FRAC_PI_4).round();
    if a == k * FRAC_PI_4 && b == l * FRAC_PI_4 {
        return (k + l).rem_euclid(8.0) * FRAC_PI_4;
    }
    (a + b).rem_euclid(TAU)
}

pub fn angles_equal(a: Real, b: Real) -> bool {
    norm_angle(a - b) < ANGLE_EPS
}

pub fn angle_is_zero(theta: Real) -> bool {
    norm_angle(theta) < ANGLE_EPS
}
