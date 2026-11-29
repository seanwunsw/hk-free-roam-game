// HK1980 Grid <-> WGS84 lon/lat, closed form, doubles (1:1 game frame). Python twin: tools/hkframe/hk80.py.
// Golden test: tools/tests/test_hk_frame.cpp against tools/tests/fixtures/golden_hk80.csv (both directions, <= 2 mm).
// Chain = PROJ EPSG:4326->2326: WGS84 -> ECEF -> inverse Helmert (EPSG:1825, coordinate frame) -> Intl 1924 -> TM.
// Game metres: x = E - E0 (east), y = N - N0 (north). UE: (x*100, -y*100) per HKAxes.h.
#pragma once
#include <cmath>

namespace HKFrame
{
constexpr double Pi = 3.14159265358979323846;
constexpr double As = Pi / (180.0 * 3600.0);
struct Ell { double A, F; };
constexpr Ell Wgs84{6378137.0, 1.0 / 298.257223563};
constexpr Ell Intl{6378388.0, 1.0 / 297.0};
constexpr double Tx = -162.619, Ty = -276.959, Tz = -161.764;
constexpr double Rx = -0.067753 * As, Ry = 2.243648 * As, Rz = 1.158828 * As, S = -1.094246e-6;
constexpr double FE = 836694.05, FN = 819069.80, K0 = 1.0;
inline double Lat0() { return (22.0 + 18.0 / 60.0 + 43.68 / 3600.0) * Pi / 180.0; }
inline double Lon0() { return (114.0 + 10.0 / 60.0 + 42.80 / 3600.0) * Pi / 180.0; }

inline void GeoToEcef(double Lon, double Lat, const Ell& E, double& X, double& Y, double& Z)
{
	const double E2 = E.F * (2 - E.F), N = E.A / std::sqrt(1 - E2 * std::sin(Lat) * std::sin(Lat));
	X = N * std::cos(Lat) * std::cos(Lon); Y = N * std::cos(Lat) * std::sin(Lon); Z = N * (1 - E2) * std::sin(Lat);
}
inline void EcefToGeo(double X, double Y, double Z, const Ell& E, double& Lon, double& Lat)
{
	const double E2 = E.F * (2 - E.F), P = std::hypot(X, Y);
	Lon = std::atan2(Y, X); Lat = std::atan2(Z, P * (1 - E2));
	for (int I = 0; I < 6; ++I)
	{
		const double N = E.A / std::sqrt(1 - E2 * std::sin(Lat) * std::sin(Lat)), H = P / std::cos(Lat) - N;
		Lat = std::atan2(Z, P * (1 - E2 * N / (N + H)));
	}
}
inline double Arc(double Lat, const Ell& E)
{
	const double E2 = E.F * (2 - E.F), E4 = E2 * E2, E6 = E4 * E2;
	return E.A * ((1 - E2 / 4 - 3 * E4 / 64 - 5 * E6 / 256) * Lat - (3 * E2 / 8 + 3 * E4 / 32 + 45 * E6 / 1024) * std::sin(2 * Lat)
		+ (15 * E4 / 256 + 45 * E6 / 1024) * std::sin(4 * Lat) - (35 * E6 / 3072) * std::sin(6 * Lat));
}
// Small-angle coordinate-frame matrix R = [[1,Rz,-Ry],[-Rz,1,Rx],[Ry,-Rx,1]]; WGS = T + (1+S) R HK.
inline void Rot(double X, double Y, double Z, double& OX, double& OY, double& OZ)
{
	OX = X + Rz * Y - Ry * Z; OY = -Rz * X + Y + Rx * Z; OZ = Ry * X - Rx * Y + Z;
}
inline void RotInv(double X, double Y, double Z, double& OX, double& OY, double& OZ)
{
	// exact inverse of the 3x3 above via its adjugate
	const double M[3][3] = {{1, Rz, -Ry}, {-Rz, 1, Rx}, {Ry, -Rx, 1}};
	const double C00 = M[1][1] * M[2][2] - M[1][2] * M[2][1], C01 = M[1][2] * M[2][0] - M[1][0] * M[2][2], C02 = M[1][0] * M[2][1] - M[1][1] * M[2][0];
	const double Det = M[0][0] * C00 + M[0][1] * C01 + M[0][2] * C02;
	const double I[3][3] = {
		{C00 / Det, (M[0][2] * M[2][1] - M[0][1] * M[2][2]) / Det, (M[0][1] * M[1][2] - M[0][2] * M[1][1]) / Det},
		{C01 / Det, (M[0][0] * M[2][2] - M[0][2] * M[2][0]) / Det, (M[0][2] * M[1][0] - M[0][0] * M[1][2]) / Det},
		{C02 / Det, (M[0][1] * M[2][0] - M[0][0] * M[2][1]) / Det, (M[0][0] * M[1][1] - M[0][1] * M[1][0]) / Det}};
	OX = I[0][0] * X + I[0][1] * Y + I[0][2] * Z; OY = I[1][0] * X + I[1][1] * Y + I[1][2] * Z; OZ = I[2][0] * X + I[2][1] * Y + I[2][2] * Z;
}

inline void LonLatToHK80(double LonDeg, double LatDeg, double& OutE, double& OutN)
{
	double X, Y, Z, HX, HY, HZ, Lon, Lat;
	GeoToEcef(LonDeg * Pi / 180, LatDeg * Pi / 180, Wgs84, X, Y, Z);
	RotInv((X - Tx) / (1 + S), (Y - Ty) / (1 + S), (Z - Tz) / (1 + S), HX, HY, HZ);
	EcefToGeo(HX, HY, HZ, Intl, Lon, Lat);
	const double E2 = Intl.F * (2 - Intl.F), Ep2 = E2 / (1 - E2);
	const double N = Intl.A / std::sqrt(1 - E2 * std::sin(Lat) * std::sin(Lat));
	const double T = std::tan(Lat) * std::tan(Lat), C = Ep2 * std::cos(Lat) * std::cos(Lat), A = (Lon - Lon0()) * std::cos(Lat);
	OutE = FE + K0 * N * (A + (1 - T + C) * A * A * A / 6 + (5 - 18 * T + T * T + 72 * C - 58 * Ep2) * std::pow(A, 5) / 120);
	OutN = FN + K0 * (Arc(Lat, Intl) - Arc(Lat0(), Intl) + N * std::tan(Lat) * (A * A / 2 + (5 - T + 9 * C + 4 * C * C) * std::pow(A, 4) / 24
		+ (61 - 58 * T + T * T + 600 * C - 330 * Ep2) * std::pow(A, 6) / 720));
}

inline void HK80ToLonLat(double E, double N, double& OutLonDeg, double& OutLatDeg)
{
	const double E2 = Intl.F * (2 - Intl.F), Ep2 = E2 / (1 - E2), A = Intl.A;
	const double M = Arc(Lat0(), Intl) + (N - FN) / K0;
	const double Mu = M / (A * (1 - E2 / 4 - 3 * E2 * E2 / 64 - 5 * E2 * E2 * E2 / 256));
	const double E1 = (1 - std::sqrt(1 - E2)) / (1 + std::sqrt(1 - E2));
	const double P1 = Mu + (3 * E1 / 2 - 27 * std::pow(E1, 3) / 32) * std::sin(2 * Mu) + (21 * E1 * E1 / 16 - 55 * std::pow(E1, 4) / 32) * std::sin(4 * Mu)
		+ (151 * std::pow(E1, 3) / 96) * std::sin(6 * Mu) + (1097 * std::pow(E1, 4) / 512) * std::sin(8 * Mu);
	const double S1 = std::sin(P1), N1 = A / std::sqrt(1 - E2 * S1 * S1), R1 = A * (1 - E2) / std::pow(1 - E2 * S1 * S1, 1.5);
	const double T1 = std::tan(P1) * std::tan(P1), C1 = Ep2 * std::cos(P1) * std::cos(P1), D = (E - FE) / (N1 * K0);
	const double Lat = P1 - (N1 * std::tan(P1) / R1) * (D * D / 2 - (5 + 3 * T1 + 10 * C1 - 4 * C1 * C1 - 9 * Ep2) * std::pow(D, 4) / 24
		+ (61 + 90 * T1 + 298 * C1 + 45 * T1 * T1 - 252 * Ep2 - 3 * C1 * C1) * std::pow(D, 6) / 720);
	const double Lon = Lon0() + (D - (1 + 2 * T1 + C1) * std::pow(D, 3) / 6 + (5 - 2 * C1 + 28 * T1 - 3 * C1 * C1 + 8 * Ep2 + 24 * T1 * T1) * std::pow(D, 5) / 120) / std::cos(P1);
	double X, Y, Z, WX, WY, WZ, OLon, OLat;
	GeoToEcef(Lon, Lat, Intl, X, Y, Z);
	Rot(X, Y, Z, WX, WY, WZ);
	EcefToGeo(Tx + (1 + S) * WX, Ty + (1 + S) * WY, Tz + (1 + S) * WZ, Wgs84, OLon, OLat);
	OutLonDeg = OLon * 180 / Pi; OutLatDeg = OLat * 180 / Pi;
}

// Game frame. The origin is subtracted in double here; convert to float only after (HK80 absolute
// values are ~8e5 m, where a float32 step is 6.25 cm). Callers must never pass E/N through float.
constexpr double DefaultE0 = 815750.0, DefaultN0 = 828800.0;
inline void LonLatToGameMetres(double LonDeg, double LatDeg, double E0, double N0, double& OutX, double& OutY)
{
	double E, N;
	LonLatToHK80(LonDeg, LatDeg, E, N);
	OutX = E - E0; OutY = N - N0;
}
inline void GameMetresToLonLat(double X, double Y, double E0, double N0, double& OutLonDeg, double& OutLatDeg)
{
	HK80ToLonLat(X + E0, Y + N0, OutLonDeg, OutLatDeg);
}
// HKAxes: UE X = east, UE Y = -north, centimetres.
inline void GameMetresToUnrealCm(double X, double Y, double& OutXcm, double& OutYcm) { OutXcm = X * 100.0; OutYcm = -Y * 100.0; }
}

