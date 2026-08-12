from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(max_length=200, help_text="Start location, e.g. 'New York, NY'")
    end = serializers.CharField(max_length=200, help_text="End location, e.g. 'Los Angeles, CA'")

    def validate_start(self, value):
        return value.strip()

    def validate_end(self, value):
        return value.strip()
