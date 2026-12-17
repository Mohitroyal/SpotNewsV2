from rest_framework import serializers


class RetrievalFilterSerializer(serializers.Serializer):
    category = serializers.CharField(required=False, allow_blank=True, max_length=120)
    language = serializers.CharField(required=False, allow_blank=True, max_length=16)
    district = serializers.CharField(required=False, allow_blank=True, max_length=120)
    state = serializers.CharField(required=False, allow_blank=True, max_length=120)
    article_id = serializers.UUIDField(required=False)
    date_from = serializers.DateTimeField(required=False)
    date_to = serializers.DateTimeField(required=False)


class ChatRequestSerializer(serializers.Serializer):
    session_id = serializers.UUIDField(required=False, allow_null=True)
    message = serializers.CharField(required=True, allow_blank=False, max_length=2000)
    language = serializers.ChoiceField(choices=["auto", "en", "te", "hi"], required=False, default="auto")
    filters = RetrievalFilterSerializer(required=False)


class CreateSessionSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_blank=True, max_length=200)
    language = serializers.ChoiceField(choices=["auto", "en", "te", "hi"], required=False, default="auto")


class SearchRequestSerializer(serializers.Serializer):
    query = serializers.CharField(required=True, allow_blank=False, max_length=500)
    top_k = serializers.IntegerField(required=False, min_value=1, max_value=15, default=5)
    filters = RetrievalFilterSerializer(required=False)
