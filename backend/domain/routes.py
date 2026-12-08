"""Assemble ferry network, dock dictionary, and travel question API slices."""

from fastapi import APIRouter

from domain import alias_routes, handover_routes, network, travel_routes

router = APIRouter()
for feature in (network.router, alias_routes.router, travel_routes.router, handover_routes.router):
    router.include_router(feature)
