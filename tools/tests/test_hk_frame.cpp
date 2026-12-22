// Golden test for hk_frame.h. Gates: fwd and inv <= 2 mm, round trip <= 1 mm, >= 1024 points,
// origin -> (0, 0), north = -Y in UE. Reads golden_hk80.csv (dir,name,lon,lat,E,N; '#' comments).
#include "hk_frame.h"
#include <cmath>
#include <cstdio>
#include <cstring>

int main(int Argc, char** Argv)
{
	if (Argc < 2) { std::fprintf(stderr, "usage: test_hk_frame golden_hk80.csv\n"); return 2; }
	FILE* F = std::fopen(Argv[1], "r");
	if (!F) { std::fprintf(stderr, "cannot open %s\n", Argv[1]); return 2; }
	char Line[512];
	double MaxF = 0, MaxI = 0, MaxRt = 0, OriginErr = 1e9;
	int Count = 0, Header = 0;
	while (std::fgets(Line, sizeof Line, F))
	{
		if (Line[0] == '#' || Line[0] == '\n') continue;
		if (!Header) { Header = 1; continue; }
		char Dir[8] = {0}, Name[64] = {0};
		double Lon, Lat, E, N;
		if (std::sscanf(Line, "%7[^,],%63[^,],%lf,%lf,%lf,%lf", Dir, Name, &Lon, &Lat, &E, &N) != 6) { std::fprintf(stderr, "bad line: %s", Line); return 2; }
		double OE, ON, OLon, OLat, RE, RN;
		if (std::strcmp(Dir, "fwd") == 0)
		{
			HKFrame::LonLatToHK80(Lon, Lat, OE, ON);
			MaxF = std::fmax(MaxF, std::fmax(std::fabs(OE - E), std::fabs(ON - N)));
		}
		else
		{
			HKFrame::HK80ToLonLat(E, N, OLon, OLat);
			MaxI = std::fmax(MaxI, std::fmax(std::fabs(OLon - Lon) * 103000.0, std::fabs(OLat - Lat) * 110760.0));
			if (std::strcmp(Name, "origin") == 0)
			{
				double X, Y;
				HKFrame::LonLatToGameMetres(Lon, Lat, HKFrame::DefaultE0, HKFrame::DefaultN0, X, Y);
				OriginErr = std::fmax(std::fabs(X), std::fabs(Y));
			}
		}
		HKFrame::HK80ToLonLat(E, N, OLon, OLat);
		HKFrame::LonLatToHK80(OLon, OLat, RE, RN);
		MaxRt = std::fmax(MaxRt, std::fmax(std::fabs(RE - E), std::fabs(RN - N)));
		++Count;
	}
	std::fclose(F);
	double UX, UY;
	HKFrame::GameMetresToUnrealCm(0.0, 100.0, UX, UY);
	const bool North = UY < 0.0 && UX == 0.0;
	std::printf("points %d  fwd max %.3f mm  inv max %.3f mm  round trip max %.3f mm  origin %.3f mm  north=-Y %s\n",
		Count, MaxF * 1000, MaxI * 1000, MaxRt * 1000, OriginErr * 1000, North ? "yes" : "NO");
	return (Count >= 1024 && MaxF <= 0.002 && MaxI <= 0.002 && MaxRt <= 0.001 && OriginErr <= 0.002 && North) ? 0 : 1;
}
